# services/fill_accounting.py
"""
Fill-derived accounting (Phase 0): positions, legs and reliability from raw executions only.

Read-only. Sources: paper = ``sandbox_trades`` JOIN ``sandbox_orders`` (db/sandbox.db);
live = ``ledger_fills`` (db/openalgo.db). Both are opened ``file:...?mode=ro``; nothing else
is read and nothing is written. The mutable strategy book (``strategy_*``) is not used.

Every execution gets three separate answers (owner rule: origin is not ownership):
* ``origin``    automated | manual | system | unknown  (who generated the order)
* ``ownership`` strategy:<name> | discretionary | unresolved  (whose P&L it counts in)
* ``reason``    strategy_tag | engine_order | manual_evidence | manual_ui |
                single_holder_close | policy_allocation | unresolved:<why>
plus ``rule_version`` and ``candidates`` (holder strategies and signed quantities).

Untagged closes (paper '' / AUTO_SQUARE_OFF; live manual fills that close a strategy holder),
per (mode, account, exchange, symbol, product, session), quantity only, in fill order:
* one opposite-side holder, |pos| == qty          -> single_holder_close (proven by position)
* >= 2 holders, all opposite side, sum|pos| == qty -> policy_allocation: every holder closes
  its FULL position. A deterministic policy, NOT proof of which order meant which leg.
* anything else -> unresolved (no_holder, opposing_holders, same_side_holders, qty_mismatch,
  prior_unresolved, discretionary_overlap). Never proportional, partial or price-based.
A live manual fill with no strategy holder on its key is discretionary.

Accounting is ``services.discretionary_reconstruction.reconstruct`` (unchanged), with the
strategy passed through ``account`` ("<account>|<strategy>"). MIS fills are partitioned by
trading session (reconstruct.session_date == utils.session.get_trading_session_date: both
SESSION_EXPIRY_TIME, default 03:00 IST); a position still open at the end of a MIS session is
an ``open_at_session_end`` residual, never carried. CNC/NRML are one partition (carried).

Only NSE/BSE executions are accounted: their contract multiplier is 1. The sandbox scales other
segments by token_db ``contract_value`` (sandbox/charge_manager._contract_value), which this
module does not read, so those executions are unresolved ``multiplier_unverified``.

Charges views: ``sandbox_recorded`` (default; charges_basis "actual" = the simulator's recorded
debit; a fill with total_charges NULL or 0 is "unknown", because the sandbox writes 0 when
charges are off or the debit failed) and ``flattrade_schedule`` (opt-in, basis "estimated",
UNCONFIRMED: SEBI fee, stamp duty and the RMS square-off penalty await owner verification; priced
per order with the dated rates in ``CHARGE_SCHEDULES`` in force on each fill's session date).
A leg touching an unknown-charge fill has charges=None and net=None, never 0.

    PYTHONPATH=. uv run python -m services.fill_accounting --mode analyze --since 2026-09-08 --check
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path

from services.discretionary_reconstruction import (
    can_open_short,
    reconstruct,
    session_date,
    sort_key,
)

logger = logging.getLogger(__name__)

RULE_VERSION = "untagged-close/1"
EPS = 1e-6
UNTAGGED = ("", "AUTO_SQUARE_OFF")
MULTIPLIER_ONE_EXCHANGES = ("NSE", "BSE")
DISCRETIONARY_STATES = ("manual", "ui_manual")
EVALUATION_START = "2026-09-08"  # earlier sessions were set-up/test activity
TEST_STRATEGIES = ("PAPER_TRADING_SMI", "SMOKE_TEST")
CHARGE_VIEWS = ("sandbox_recorded", "flattrade_schedule", "sandbox_recorded_estimated")

# Estimated-charge fallback for Sandbox fills with no recorded charge. The sandbox wrote 0 in
# total_charges before 2026-12-08, so those fills are priced here from the same rate card the
# simulator uses today (sandbox.charges.compute_charges with its default brokerage plan). Three
# states are never merged: recorded (exact), estimated typical (this fallback) and unknown (a fill
# that cannot be priced). Recorded charges are never overwritten. Env switch, default on; off
# reproduces the old behaviour exactly (unknown legs, net withheld).
ESTIMATE_SWITCH = "STRATEGY_PNL_ESTIMATE_UNKNOWN_CHARGES"
ESTIMATE_SOURCE = "sandbox_typical_estimate"
ESTIMATE_LABEL_NOTE = "typical sandbox charge rates; actual may differ"


def estimate_unknown_enabled() -> bool:
    """True unless STRATEGY_PNL_ESTIMATE_UNKNOWN_CHARGES is set to a false value (default on)."""
    value = os.getenv(ESTIMATE_SWITCH, "true").strip().lower()
    return value not in ("0", "false", "no", "off")


def estimate_leg_charge(e: dict, rates: dict | None = None) -> float | None:
    """Typical charge of one whole execution (never a pro-rated part), or None when not priceable.

    Pure: no I/O. The rate card is ``sandbox.charges.compute_charges`` (brokerage lower of the
    flat amount and the percentage, STT, stamp duty, exchange transaction, SEBI, GST), with the
    simulator's default brokerage plan unless ``rates`` maps a segment key to (flat, percent).
    Only NSE/BSE executions are priced (contract multiplier 1, as everywhere in this module);
    anything else, or a fill without a positive price and quantity, is None (unknown, never 0).
    """
    from decimal import Decimal

    from sandbox.charges import SEGMENTS_BY_KEY, classify_segment, compute_charges

    exchange = str(e.get("exchange") or "").upper()
    qty, price = float(e.get("qty") or 0), float(e.get("price") or 0)
    if exchange not in MULTIPLIER_ONE_EXCHANGES or qty <= 0 or price <= 0:
        return None
    key = classify_segment(exchange, str(e.get("product") or ""), str(e.get("symbol") or ""))
    segment = SEGMENTS_BY_KEY.get(key or "")
    if segment is None:
        return None
    flat, percent = (rates or {}).get(key, (segment.default_flat, segment.default_percent))
    total = compute_charges(
        key,
        exchange,
        str(e.get("side") or ""),
        Decimal(repr(price)) * Decimal(repr(qty)),
        Decimal(str(flat)),
        Decimal(str(percent)),
    ).total
    return float(total)


# Identical filled orders this close are duplicate suspects. Same window and chaining as
# signal_engine/analysis/pages_vs_fills.DUPLICATE_WINDOW_SECONDS; untagged fills are included here.
DUP_WINDOW_S = 120.0
# The products this module knows how to account: MIS is partitioned per session, CNC carried.
# Any other product (NRML, a blank, a new code) is never guessed to behave like either: its
# executions are unresolved ``product_unverified`` and flagged, and no P&L is derived from them.
KNOWN_PRODUCTS = ("MIS", "CNC")
INTEGRITY_KINDS = (
    "duplicate_suspect",
    "overfill",
    "missing_execution",
    "unresolved_attribution",
    "policy_allocation",
    "unknown_charges",
    "no_price_or_qty",
    "product_unverified",
    "late_or_unintended_execution",
    "quarantined",
)
# Two integrity categories over the execution-level kinds. Kind names are kept unchanged from
# Phase 0-2 (renaming would change earlier outputs); "category" groups them consistently.
INTEGRITY_CATEGORY = {
    "duplicate_suspect": "duplicate_order_or_execution",  # distinct orders, 120 s detector
    "overfill": "duplicate_order_or_execution",  # one order filled more than its quantity
    "late_or_unintended_execution": "late_or_unintended_execution",
}
# late-exec/1: a tagged fill whose order meant to reduce the strategy's position (a SL/SL-M
# protective order, or the strategy held the opposite side when the order was placed) but which
# executed when the strategy's fill-derived position was already flat, same-side or smaller than
# the fill, so it opened or flipped a position. The fill is real: counted, flagged, never dropped.
LATE_RULE_VERSION = "late-exec/1"
PROTECTIVE_ORDER_TYPES = ("SL", "SL-M")
# Sessions whose execution data cannot be trusted for evaluation. Kept visible, marked.
QUARANTINED_SESSIONS = {
    "2026-09-24": "quarantined: cause of duplicate burst unknown",
}
SCHEDULE_NOTE = "estimated, UNCONFIRMED (SEBI fee, stamp duty, RMS penalty pending owner check)"
# Dated charge rates for the estimated view (``flattrade_schedule``): the one place those rates
# live. A leg is priced with the entry in force on its session date (the latest effective_from on
# or before it), so identical executions always get identical charges, whoever is logged in.
# Never edit a published entry's rates: add a new entry with a later effective_from, so sessions
# priced before keep the rates they were priced with. Only intraday (MIS) NSE/BSE equity is
# listed; anything else is not priced (charges unknown), never guessed. The rates equal
# portfolio.costs.india_intraday(broker="flattrade") as read on 2026-10-01 (that file is pinned by
# a frozen research protocol, so the dated copy lives here). effective_from is 2026-10-01, the
# date these rates were read and recorded (portfolio/broker_fees.py verified_on; the NSE
# transaction rate in portfolio/costs.py was out of date before it). No source records the rates
# in force earlier, so legs before it are not estimated (charges unknown), never backdated.
CHARGE_SCHEDULES = (
    {
        "id": "flattrade@2026-10-01",
        "effective_from": "2026-10-01",
        "broker": "flattrade",
        "confirmed": False,
        "note": SCHEDULE_NOTE,
        "source": "https://flattrade.in/charges/ (read 2026-10-01); statutory rates as published",
        "MIS": {
            "brokerage_rate": 0.0,  # per order, fraction of the order value
            "brokerage_cap": 0.0,  # rupees per order, 0 = no cap
            "stt_sell": 0.00025,
            "exchange_txn": {"NSE": 0.0000307, "BSE": 0.0000375},
            "sebi": 10.0 / 1_00_00_000,
            "stamp_buy": 0.00003,
            "gst": 0.18,
        },
    },
)


def rupees(value: float) -> float:
    """One money figure rounded to the paisa, the single rounding rule of the P&L pages.

    Pro-rated recorded charges carry sub-paisa parts (31.114), so a sum can end on an exact
    half paisa (3,238.555). Rounding it in different places gave tables that disagreed by a
    paisa. The rule: drop binary float noise at 6 decimals, then round half to even
    (Python's own round() rule) with Decimal, once, on the unrounded sum.
    """
    from decimal import ROUND_HALF_EVEN, Decimal

    return float(Decimal(repr(round(float(value), 6))).quantize(Decimal("0.01"), ROUND_HALF_EVEN))


def net_rupees(gross_sum: float, charge_sum: float) -> float:
    """Net to the paisa: the rounded gross less the rounded charges, each sum unrounded.

    Netting the two shown figures keeps gross - charges = net true on every row that shows
    all three.
    """
    return round(rupees(gross_sum) - rupees(charge_sum), 2)


# ---------------------------------------------------------------- read-only loaders


def db_path(env_name: str, default: str) -> str:
    """The SQLite file of a SQLAlchemy URL env var (the repo's own convention)."""
    url = os.getenv(env_name, default)
    if not url.startswith("sqlite:///"):
        raise ValueError(f"{env_name} is not a SQLite URL")
    return url[len("sqlite:///") :]


def connect_ro(path: str) -> sqlite3.Connection:
    if not Path(path).is_file():
        raise FileNotFoundError(path)
    return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)


def _ts(value) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value))


def load_paper(path: str | None = None) -> list[dict]:
    path = path or db_path("SANDBOX_DATABASE_URL", "sqlite:///db/sandbox.db")
    with closing(connect_ro(path)) as con:
        cols = {r[1] for r in con.execute("PRAGMA table_info(sandbox_orders)")}
        opt = ", ".join(  # order type/time are optional (minimal test schemas lack them)
            f"o.{c}" if c in cols else "NULL" for c in ("price_type", "order_timestamp")
        )
        rows = con.execute(
            "SELECT t.id, t.tradeid, t.orderid, t.user_id, t.symbol, t.exchange, t.product, "
            "t.action, t.quantity, t.price, t.trade_timestamp, t.total_charges, "
            f"COALESCE(o.strategy, t.strategy, ''), o.quantity, {opt} "
            "FROM sandbox_trades t LEFT JOIN sandbox_orders o ON o.orderid = t.orderid"
        ).fetchall()
    out = []
    for r in rows:
        strategy = r[12] or ""
        tagged = strategy not in UNTAGGED
        out.append(
            {
                "exec_id": f"paper:{r[0]}",
                "mode": "analyze",
                "ts": _ts(r[10]),
                "symbol": r[4],
                "exchange": r[5],
                "product": r[6],
                "side": str(r[7]).upper(),
                "qty": float(r[8] or 0),  # NULL/0 -> unresolved:no_price_or_qty, never dropped
                "price": float(r[9] or 0),
                "order_id": r[2],
                "fill_id": r[1],
                "account": r[3] or "",
                "broker": "sandbox",
                "raw_strategy": strategy,
                "attribution_state": None,
                "origin": "automated"
                if tagged
                else ("system" if strategy == "AUTO_SQUARE_OFF" else "unknown"),
                "recorded_charges": r[11],
                "order_qty": None if r[13] is None else float(r[13]),
                "order_type": r[14],
                "order_ts": None if r[15] is None else _ts(r[15]),
            }
        )
    return out


def _evidence(text) -> dict:
    try:
        value = json.loads(text) if text else None
    except ValueError:
        value = None
    return value if isinstance(value, dict) else {}


def load_live(path: str | None = None) -> list[dict]:
    path = path or db_path("DATABASE_URL", "sqlite:///db/openalgo.db")
    with closing(connect_ro(path)) as con:
        rows = con.execute(
            "SELECT id, broker, account, order_id, fill_id, symbol, exchange, product, side, qty, "
            "price, fill_time, attribution_state, strategy, source_evidence FROM ledger_fills"
        ).fetchall()
    out = []
    for r in rows:
        state, ev = r[12], _evidence(r[14])
        if state in ("strategy_tag", "strategy_engine"):
            origin = "automated"
        elif state in DISCRETIONARY_STATES:
            origin = "manual"
        elif ev.get("sm"):
            origin = "system"
        elif ev.get("ob") == "ok" and str(ev.get("os") or "").upper() == "API":
            origin = "automated"
        else:
            origin = "unknown"
        out.append(
            {
                "exec_id": f"live:{r[0]}",
                "mode": "live",
                "ts": _ts(r[11]),
                "symbol": r[5],
                "exchange": r[6],
                "product": r[7],
                "side": str(r[8]).upper(),
                "qty": float(r[9]),
                "price": float(r[10]),
                "order_id": r[3],
                "fill_id": r[4],
                "account": r[2] or "",
                "broker": r[1] or "",
                "raw_strategy": r[13] or "",
                "attribution_state": state,
                "origin": origin,
                "recorded_charges": None,
                "order_qty": None,
                "evidence": ev,
            }
        )
    return out


# ---------------------------------------------------------------- ownership


def _order(e: dict) -> tuple:  # same order as reconstruct.sort_key
    return (e["ts"], str(e["order_id"] or ""), str(e["fill_id"] or ""), e["exec_id"])


def _sess(e: dict) -> str:
    return session_date(e["ts"]).isoformat()


def _key(e: dict) -> tuple:
    return (e["mode"], e["account"], e["exchange"], e["symbol"], e["product"])


def _attr(e, ownership, reason, candidates=(), allocations=()):
    return {
        "exec_id": e["exec_id"],
        "origin": e["origin"],
        "ownership": ownership,
        "reason": reason,
        "rule_version": RULE_VERSION,
        "candidates": list(candidates),
        "allocations": list(allocations),
    }


def _move(book: dict, k, signed: float, e: dict) -> None:
    """Quantity-only position update that mirrors reconstruct (CNC never goes short)."""
    q = book.get(k, 0.0) + signed
    if q < -EPS and not can_open_short(e["exchange"], e["product"]) and book.get(k, 0.0) >= -EPS:
        q = 0.0  # reconstruct orphans the excess (opening_unknown)
    book[k] = 0.0 if abs(q) < EPS else q


def resolve_ownership(
    execs: list[dict], rule_version: str = RULE_VERSION, allow_policy: bool = True
) -> dict[str, dict]:
    """exec_id -> attribution. Deterministic for the same inputs and rule version.

    ``allow_policy=False`` is a SENSITIVITY view only: multi-holder exact closes stay
    unresolved (``unresolved:policy_not_applied``) instead of being policy-allocated."""
    if rule_version != RULE_VERSION:
        raise ValueError(f"unknown rule version {rule_version}")
    out: dict[str, dict] = {}
    strat: dict[tuple, float] = {}  # key + (strategy,) -> signed qty
    disc: dict[tuple, float] = {}
    filled: dict[str, float] = defaultdict(float)
    dirty: set = set()
    cur = None
    for e in sorted(execs, key=_order):
        s = _sess(e)
        if s != cur:  # MIS session boundary: nothing MIS carries into the next session
            for book in (strat, disc):
                for k in [k for k in book if k[4] == "MIS"]:
                    book[k] = 0.0
            dirty.clear()
            cur = s
        key, sign = _key(e), (1.0 if e["side"] == "BUY" else -1.0)
        if str(e["exchange"]).upper() not in MULTIPLIER_ONE_EXCHANGES:
            out[e["exec_id"]] = _attr(e, "unresolved", "unresolved:multiplier_unverified")
            continue
        if e["product"] not in KNOWN_PRODUCTS:
            out[e["exec_id"]] = _attr(e, "unresolved", "unresolved:product_unverified")
            dirty.add(key)
            continue
        if not (e["qty"] > EPS and e["price"] > EPS):
            out[e["exec_id"]] = _attr(e, "unresolved", "unresolved:no_price_or_qty")
            dirty.add(key)
            continue
        if e["order_qty"] is not None:
            filled[e["order_id"]] += e["qty"]
            if filled[e["order_id"]] > e["order_qty"] + EPS:
                out[e["exec_id"]] = _attr(e, "unresolved", "unresolved:overfill")
                continue
        state = e["attribution_state"]
        if (e["mode"] == "analyze" and e["raw_strategy"] not in UNTAGGED) or state in (
            "strategy_tag",
            "strategy_engine",
        ):
            name = e["raw_strategy"]
            if not name:  # live strategy state without a name: never guessed
                out[e["exec_id"]] = _attr(e, "unresolved", "unresolved:strategy_unnamed")
                dirty.add(key)
                continue
            reason = "engine_order" if state == "strategy_engine" else "strategy_tag"
            out[e["exec_id"]] = _attr(e, f"strategy:{name}", reason)
            _move(strat, key + (name,), sign * e["qty"], e)
            continue
        if e["mode"] == "live" and state not in DISCRETIONARY_STATES:
            why = "system_marker" if e["origin"] == "system" else "ledger_unresolved"
            out[e["exec_id"]] = _attr(e, "unresolved", f"unresolved:{why}")
            dirty.add(key)
            continue
        holders = {k[5]: q for k, q in strat.items() if k[:5] == key and abs(q) > EPS}
        cands = [{"strategy": n, "qty": q} for n, q in sorted(holders.items())]
        if e["mode"] == "live" and not holders:
            reason = "manual_ui" if state == "ui_manual" else "manual_evidence"
            out[e["exec_id"]] = _attr(e, "discretionary", reason)
            _move(disc, key, sign * e["qty"], e)
            continue
        opp = {n: q for n, q in holders.items() if q * sign < 0}
        same = {n: q for n, q in holders.items() if q * sign > 0}
        if not holders:
            why = "no_holder"
        elif same:
            why = "opposing_holders" if opp else "same_side_holders"
        elif abs(sum(abs(q) for q in opp.values()) - e["qty"]) > EPS:
            why = "qty_mismatch"
        elif key in dirty:
            why = "prior_unresolved"
        elif abs(disc.get(key, 0.0)) > EPS:
            why = "discretionary_overlap"
        else:
            why = None
        if why is None and len(opp) > 1 and not allow_policy:
            why = "policy_not_applied"
        if why:
            out[e["exec_id"]] = _attr(e, "unresolved", f"unresolved:{why}", cands)
            dirty.add(key)
            continue
        reason = "single_holder_close" if len(opp) == 1 else "policy_allocation"
        allocs = [(n, abs(q)) for n, q in sorted(opp.items())]
        owner = (
            f"strategy:{allocs[0][0]}"
            if len(allocs) == 1
            else "strategy:" + ",".join(n for n, _ in allocs)
        )
        out[e["exec_id"]] = _attr(e, owner, reason, cands, allocs)
        for n, _ in allocs:
            strat[key + (n,)] = 0.0
    return out


# ---------------------------------------------------------------- reconstruction


def _fill(
    e: dict, account: str, qty: float, broker: str, fid: str | None = None, estimate: bool = False
) -> dict:
    share = qty / e["qty"]
    chg = e["recorded_charges"]
    known = chg is not None and float(chg) > 0
    out = {
        "id": fid or e["exec_id"],
        "parent": e["exec_id"],
        "broker": broker,
        "account": account,
        "order_id": e["order_id"],
        "fill_id": e["fill_id"],
        "symbol": e["symbol"],
        "exchange": e["exchange"],
        "product": e["product"],
        "side": e["side"],
        "qty": qty,
        "price": e["price"],
        "fill_time": e["ts"],
        "rec_charge": float(chg) * share if known else None,
    }
    if estimate and not known:
        # Only a fill whose recorded charge is not above 0 is priced. That includes fills whose
        # Sandbox charges were deliberately zero (charges off), which are estimated as well: the
        # data cannot tell "not recorded" from "zero by choice", and no date cutoff is applied.
        # The whole execution is priced once (brokerage is per order) and then shared out like a
        # recorded charge would be.
        whole = estimate_leg_charge(e) if e.get("mode") == "analyze" else None
        out["est_charge"] = None if whole is None else whole * share
    return out


def _partition_key(fill: dict) -> str:
    """MIS: its trading session; CNC/NRML/other: one carried partition."""
    return session_date(fill["fill_time"]).isoformat() if fill["product"] == "MIS" else "CARRY"


def schedule_in_force(day: str, schedules=None) -> dict | None:
    """The CHARGE_SCHEDULES entry for session ``day`` (ISO date), or None before the first one."""
    found = None
    for entry in sorted(schedules or CHARGE_SCHEDULES, key=lambda e: e["effective_from"]):
        if entry["effective_from"] <= day:
            found = entry
    return found


def estimate_schedule(exchange: str, product: str, _broker, when: datetime):
    """The estimated-charge schedule for one order or leg, built from the entry in force on its
    session date; None when that date has no entry or the instrument is not listed.
    The arithmetic is portfolio.costs (Charge, CostSchedule); only the rates come from here."""
    entry = schedule_in_force(session_date(when).isoformat())
    rates = entry.get(product) if entry else None
    if entry is None or rates is None or exchange not in rates["exchange_txn"]:
        return None
    from portfolio.costs import Charge, CostSchedule  # lazy: imports the logging setup

    return CostSchedule(
        name=f"{entry['id']} {product} {exchange}",
        tax_rate=rates["gst"],
        charges=(
            Charge(
                key="brokerage",
                label="Brokerage",
                basis="order",
                rate=rates["brokerage_rate"],
                cap=rates["brokerage_cap"],
                taxed=True,
            ),
            Charge(key="stt", label="STT", basis="sell", rate=rates["stt_sell"]),
            Charge(
                key="exchange_txn",
                label="Exchange txn charge",
                basis="turnover",
                rate=rates["exchange_txn"][exchange],
                taxed=True,
            ),
            Charge(
                key="sebi", label="SEBI charges", basis="turnover", rate=rates["sebi"], taxed=True
            ),
            Charge(key="stamp_duty", label="Stamp duty", basis="buy", rate=rates["stamp_buy"]),
        ),
    )


def _price_leg_with_estimate(t: dict, links: list[dict], by_id: dict) -> None:
    """One leg's charge: the recorded debit of each fill where there is one, else its typical
    estimate. A leg any of whose fills can be neither is unknown (charges None, net None).
    Recorded parts are never replaced; ``charges_exact_part`` and ``charges_estimated_part`` keep
    the two apart so the leg total is the exact part plus the estimated part, counted once."""
    exact = estimated = 0.0
    for lk in links:
        f = by_id[lk["fill_ref"]]
        portion = lk["qty_used"] / f["qty"]
        if f["rec_charge"] is not None:
            exact += f["rec_charge"] * portion
        elif f.get("est_charge") is not None:
            estimated += f["est_charge"] * portion
        else:
            t.update(charges=None, charges_basis="unknown", charges_source="none", net=None)
            return
    charged = exact + estimated
    t.update(
        charges=charged,
        charges_basis="estimated_typical" if estimated else "actual",
        charges_source=ESTIMATE_SOURCE if estimated else "sandbox_recorded",
        charges_exact_part=exact,
        charges_estimated_part=estimated,
        net=t["realized_pnl"] - charged,
    )


def _partitioned(fills: list[dict], charges: str) -> dict:
    """reconstruct per MIS session (CNC/NRML: one carried partition); residuals flagged."""
    parts: dict[str, list] = defaultdict(list)
    for f in fills:
        parts[_partition_key(f)].append(f)
    res: dict[str, list] = {
        "trades": [],
        "positions": [],
        "residuals": [],
        "orphans": [],
        "links": [],
    }
    by_id = {f["id"]: f for f in fills}
    for part, fs in sorted(parts.items()):
        r = reconstruct(fs)
        if charges == "flattrade_schedule":
            from services.discretionary_charges import allocate_charges  # lazy: imports DB modules

            allocate_charges(r, {f["id"]: f for f in fs}, schedule_lookup=estimate_schedule)
        base = len(res["trades"])
        for t in r["trades"]:
            t["partition"] = part
            res["trades"].append(t)
        for lk in r["links"]:
            lk = dict(lk, partition=part)
            if "trade_idx" in lk:
                lk["trade_idx"] += base
            res["links"].append(lk)
        for p in r["positions"]:
            p["partition"] = part
            if p["status"] == "OPEN":
                (res["residuals"] if part != "CARRY" else res["positions"]).append(p)
        res["orphans"] += r["orphans"]
    refs = defaultdict(set)
    for lk in res["links"]:
        if "trade_idx" in lk:
            refs[lk["trade_idx"]].add(by_id[lk["fill_ref"]]["parent"])
    for i, t in enumerate(res["trades"]):
        t["strategy"] = t["account"].split("|", 1)[1]
        t["gross"] = t["realized_pnl"]
        t["exec_ids"] = sorted(refs[i])
    if charges == "flattrade_schedule":
        for t in res["trades"]:
            entry = schedule_in_force(t["trade_date"]) if t.get("charges") is not None else None
            t.update(
                charges_basis="estimated" if entry else "unknown",
                charges_source=f"schedule:{entry['id']}" if entry else "none",
                charges_schedule=entry["id"] if entry else None,
                charges_effective_from=entry["effective_from"] if entry else None,
                net=t["net_pnl"] if entry else None,
                charges_note=SCHEDULE_NOTE,
            )
            if not entry:
                t["charges"] = None
    else:
        legs = defaultdict(list)
        for lk in res["links"]:
            if "trade_idx" in lk:
                legs[lk["trade_idx"]].append(lk)
        for i, t in enumerate(res["trades"]):
            if charges == "sandbox_recorded_estimated":
                _price_leg_with_estimate(t, legs[i], by_id)
                continue
            parts_ = [by_id[lk["fill_ref"]]["rec_charge"] for lk in legs[i]]
            if any(c is None for c in parts_):
                t.update(charges=None, charges_basis="unknown", charges_source="none", net=None)
                continue
            c = sum(
                by_id[lk["fill_ref"]]["rec_charge"] * lk["qty_used"] / by_id[lk["fill_ref"]]["qty"]
                for lk in legs[i]
            )
            t.update(
                charges=c,
                charges_basis="actual",
                charges_source="sandbox_recorded",
                net=t["realized_pnl"] - c,
            )
    return res


EXCLUDED_REASONS = (
    "unresolved:overfill",
    "unresolved:multiplier_unverified",
    "unresolved:no_price_or_qty",
    "unresolved:product_unverified",
)


def derive(
    execs: list[dict],
    charges: str = "sandbox_recorded",
    allow_policy: bool = True,
    integrity: bool = True,
) -> dict:
    """Ownership + reconstruction + reliability for one mode's executions."""
    if charges not in CHARGE_VIEWS:
        raise ValueError(f"charges view must be one of {CHARGE_VIEWS}")
    attrs = resolve_ownership(execs, allow_policy=allow_policy)
    broker = lambda e: "flattrade" if charges == "flattrade_schedule" else e["broker"]  # noqa: E731
    est = charges == "sandbox_recorded_estimated"
    sfills, dfills, afills = [], [], []
    for e in execs:
        a = attrs[e["exec_id"]]
        if a["reason"] in EXCLUDED_REASONS:
            continue
        afills.append(_fill(e, f"{e['account']}|*", e["qty"], broker(e), estimate=est))
        if a["allocations"]:
            for n, q in a["allocations"]:
                sfills.append(
                    _fill(
                        e, f"{e['account']}|{n}", q, broker(e), f"{e['exec_id']}#{n}", estimate=est
                    )
                )
        elif a["ownership"].startswith("strategy:"):
            sfills.append(
                _fill(e, f"{e['account']}|{a['ownership'][9:]}", e["qty"], broker(e), estimate=est)
            )
        elif a["ownership"] == "discretionary":
            dfills.append(
                _fill(e, f"{e['account']}|DISCRETIONARY", e["qty"], broker(e), estimate=est)
            )
    out = {
        "attributions": attrs,
        "strategy": _partitioned(sfills, charges),
        "discretionary": _partitioned(dfills, charges),
        "account": _partitioned(afills, charges),
        "inputs": {"strategy": sfills, "discretionary": dfills, "account": afills},
    }
    for t in out["strategy"]["trades"]:
        a = attrs[t["closing_fill"].split("#")[0]]
        t.update(exit_reason=a["reason"], exit_origin=a["origin"])
    out["reliability"] = reliability(execs, out)
    out["buckets"] = buckets(execs, out)
    if integrity:
        out["integrity"] = integrity_exceptions(execs, out, charges, allow_policy)
    return out


# ---------------------------------------------------------------- execution integrity


def duplicate_suspects(execs: list[dict]) -> list[list[dict]]:
    """Clusters of distinct orders with identical strategy tag, symbol, product, side and qty,
    each filled within DUP_WINDOW_S of the previous one. The first fill is the original; the
    rest are suspected copies. Suspects are flagged, never dropped from the headline."""
    groups: dict[tuple, list] = defaultdict(list)
    for e in sorted(execs, key=_order):
        k = (e["raw_strategy"], e["account"], e["exchange"], e["symbol"], e["product"], e["side"])
        groups[k + (round(e["qty"], 6),)].append(e)
    out = []
    for fills in groups.values():
        cl: list[dict] = []
        for e in fills:
            if cl and (e["ts"] - cl[-1]["ts"]).total_seconds() <= DUP_WINDOW_S:
                if e["order_id"] != cl[-1]["order_id"]:
                    cl.append(e)
                continue
            if len(cl) > 1:
                out.append(cl)
            cl = [e]
        if len(cl) > 1:
            out.append(cl)
    return sorted(out, key=lambda c: _order(c[0]))


def late_or_unintended(d: dict, execs: list[dict]) -> list[dict]:
    """late-exec/1 over the fill-derived strategy positions (d["inputs"]["strategy"], so
    rule-attributed untagged closes count, overfill excess does not). One record per flagged
    tagged fill: excess = quantity beyond what the strategy held on the opposite side."""
    by_id = {e["exec_id"]: e for e in execs}
    lines: dict[tuple, list] = defaultdict(list)
    for f in sorted(d["inputs"]["strategy"], key=sort_key):
        k = (f["account"], f["exchange"], f["symbol"], f["product"], _partition_key(f))
        lines[k].append(f)
    out = []
    for k, fills in lines.items():
        pos, hist = 0.0, []  # hist: (fill_time, position after the fill)
        for f in fills:
            e = by_id[f["parent"]]
            sign = 1.0 if f["side"] == "BUY" else -1.0
            if e["raw_strategy"] not in UNTAGGED:
                o_ts = e.get("order_ts")
                at_order = None
                if o_ts is not None:
                    at_order = 0.0
                    for t, p in hist:
                        if t >= o_ts:
                            break
                        at_order = p
                protective = e.get("order_type") in PROTECTIVE_ORDER_TYPES
                reducing = at_order is not None and at_order * sign < -EPS
                if protective or reducing:
                    room = max(0.0, -pos * sign)
                    excess = f["qty"] - room
                    if excess > EPS:
                        out.append(
                            {
                                "exec": e,
                                "strategy": k[0].split("|", 1)[1],
                                "excess": excess,
                                "room": room,
                                "position_before_fill": pos,
                                "position_at_order": at_order,
                                "intent": "protective order"
                                if protective
                                else "reducing order (opposite position when placed)",
                            }
                        )
            pos += sign * f["qty"]
            hist.append((f["fill_time"], pos))
    return sorted(out, key=lambda x: _order(x["exec"]))


def integrity_exceptions(
    execs: list[dict], d: dict, charges: str = "sandbox_recorded", allow_policy: bool = True
) -> list[dict]:
    """Execution/data-integrity exceptions, SEPARATE from accounting discrepancies. Each one
    keeps exec/order ids and, where a choice exists, the headline and the alternative view.
    Annotates d["reliability"] rows (integrity_exceptions, integrity_status) and strategy legs
    (integrity). Never changes executions_complete or attribution_basis."""
    rel = {(r["strategy"], r["session"]): r for r in d["reliability"]}
    attrs = d["attributions"]
    out: list[dict] = []

    def add(kind, session, strategy, symbol, ex, **kw):
        out.append(
            {
                "kind": kind,
                "session": session,
                "strategy": strategy,
                "symbol": symbol,
                "exec_ids": [e["exec_id"] for e in ex],
                "order_ids": sorted({e["order_id"] for e in ex}),
                **kw,
            }
        )

    def owners(e):
        a = attrs[e["exec_id"]]
        if a["allocations"]:
            return [n for n, _ in a["allocations"]]
        if a["ownership"].startswith("strategy:"):
            return [a["ownership"][9:]]
        return [c["strategy"] for c in a["candidates"]] or ["(unattributed)"]

    pnl = lambda dd: {(r["strategy"], r["session"]): r["fills_pnl"] for r in dd["reliability"]}  # noqa: E731
    acct_pnl: dict[str, float] = defaultdict(float)
    for t in d["account"]["trades"]:
        acct_pnl[t["closing_fill"]] += t["realized_pnl"]
    head = pnl(d)
    # duplicate suspects: headline counts them (genuine sandbox executions); alternative drops copies
    clusters = duplicate_suspects(execs)
    copies = {e["exec_id"] for cl in clusters for e in cl[1:]}
    late = late_or_unintended(d, execs)
    late_ids = {x["exec"]["exec_id"] for x in late}
    trimmed = {x["exec"]["exec_id"]: x["room"] for x in late}

    def without(drop: set, trim: dict) -> list[dict]:
        """execs minus dropped copies, late fills cut to the quantity the position could absorb
        (recorded charges scaled with the quantity)."""
        out_ = []
        for e in execs:
            if e["exec_id"] in drop:
                continue
            if e["exec_id"] in trim:
                q = trim[e["exec_id"]]
                if q <= EPS:
                    continue
                c = e["recorded_charges"]
                e = dict(e, qty=q, recorded_charges=None if c is None else float(c) * q / e["qty"])
            out_.append(e)
        return out_

    both = pnl(derive(without(copies, trimmed), charges, allow_policy, False)) if late else {}
    if copies:
        alt = pnl(
            derive([e for e in execs if e["exec_id"] not in copies], charges, allow_policy, False)
        )
        for cl in clusters:
            for s in sorted({n for e in cl for n in owners(e)}):
                k = (s, _sess(cl[0]))
                add(
                    "duplicate_suspect",
                    k[1],
                    s,
                    cl[0]["symbol"],
                    cl,
                    detail=f"{len(cl)} identical {cl[0]['side']} {cl[0]['qty']:g} orders within "
                    f"{(cl[-1]['ts'] - cl[0]['ts']).total_seconds():.3f}s",
                    headline="counted",
                    pnl_headline=head.get(k, 0.0),
                    pnl_alternative=alt.get(k, 0.0),
                    alternative="strategy-session P&L without all suspected copies",
                    also_late=sorted({e["exec_id"] for e in cl} & late_ids),
                )
    # late or unintended execution: headline counts the real fill; alternative trims it to the
    # quantity the strategy actually held (dropping it when the strategy was flat or same-side)
    if late:
        alt_l = pnl(derive(without(set(), trimmed), charges, allow_policy, False))
        for x in late:
            e, k = x["exec"], (x["strategy"], _sess(x["exec"]))
            add(
                "late_or_unintended_execution",
                k[1],
                k[0],
                e["symbol"],
                [e],
                detail=f"{x['intent']} {e['side']} {e['qty']:g} ({e.get('order_type') or '?'}, "
                f"placed {_iso(e.get('order_ts'))}, filled {_iso(e['ts'])}); strategy position "
                f"before fill {x['position_before_fill']:g}, at order "
                f"{'n/a' if x['position_at_order'] is None else format(x['position_at_order'], 'g')}"
                f"; unintended qty {x['excess']:g}",
                headline="counted",
                pnl_headline=head.get(k, 0.0),
                pnl_alternative=alt_l.get(k, 0.0),
                alternative="strategy-session P&L with the fill cut to the position it could close",
                rule_version=LATE_RULE_VERSION,
                fill_id=e["fill_id"],
                order_type=e.get("order_type"),
                order_ts=_iso(e.get("order_ts")),
                fill_ts=_iso(e["ts"]),
                unintended_qty=round(x["excess"], 6),
                also_duplicate_suspect=e["exec_id"] in copies,
            )
    # overfill: headline excludes the excess fill; alternative includes it
    over = [e for e in execs if attrs[e["exec_id"]]["reason"] == "unresolved:overfill"]
    if over:
        ids = {e["order_id"] for e in over}
        alt = pnl(
            derive(
                [dict(e, order_qty=None) if e["order_id"] in ids else e for e in execs],
                charges,
                allow_policy,
                False,
            )
        )
        for e in over:
            sibs = [x for x in execs if x["order_id"] == e["order_id"]]
            for s in owners(e) if e["raw_strategy"] in UNTAGGED else [e["raw_strategy"]]:
                k = (s, _sess(e))
                add(
                    "overfill",
                    k[1],
                    s,
                    e["symbol"],
                    sibs,
                    detail=f"order qty {e['order_qty']:g}, fills "
                    f"{sum(x['qty'] for x in sibs):g}; excluded {e['exec_id']}",
                    headline="excluded",
                    pnl_headline=head.get(k, 0.0),
                    pnl_alternative=alt.get(k, 0.0),
                    alternative="strategy-session P&L with the excess fill included",
                )
    for e in execs:
        a = attrs[e["exec_id"]]
        if a["reason"] == "unresolved:no_price_or_qty":
            add(
                "no_price_or_qty",
                _sess(e),
                e["raw_strategy"] or "(unattributed)",
                e["symbol"],
                [e],
                detail=f"qty {e['qty']} price {e['price']}",
                headline="excluded",
            )
        elif a["reason"] == "unresolved:product_unverified":
            add(
                "product_unverified",
                _sess(e),
                e["raw_strategy"] or "(unattributed)",
                e["symbol"],
                [e],
                detail=f"product {e['product']!r} is not MIS or CNC; not accounted",
                headline="excluded",
            )
        elif a["ownership"] == "unresolved" and a["reason"] not in EXCLUDED_REASONS:
            for s in owners(e):
                add(
                    "unresolved_attribution",
                    _sess(e),
                    s,
                    e["symbol"],
                    [e],
                    detail=a["reason"],
                    headline="excluded",
                    account_pnl=round(acct_pnl.get(e["exec_id"], 0.0), 2),
                )
    # missing execution: MIS left open at session end in the fills (settled or carried without
    # a fill by the venue); per strategy and at account level
    for r in d["reliability"]:
        for item in r["open_at_session_end"] + r["account_missing_close"]:
            add(
                "missing_execution",
                r["session"],
                r["strategy"],
                item.split()[0],
                [],
                detail=f"open at session end in fills: {item}",
                headline="not closed",
            )
    # policy allocation and unknown charges per strategy-session
    pol = defaultdict(float)
    unk = defaultdict(int)
    legs = defaultdict(int)
    for t in d["strategy"]["trades"]:
        k = (t["strategy"], t["trade_date"])
        legs[k] += 1
        flags = []
        if t["exit_reason"] == "policy_allocation":
            pol[k] += t["realized_pnl"]
            flags.append("policy_allocation")
        if t["charges_basis"] == "unknown":
            unk[k] += 1
            flags.append("unknown_charges")
        if copies & set(t.get("exec_ids", ())):
            flags.append("duplicate_suspect")
        if late_ids & set(t.get("exec_ids", ())):
            flags.append("late_or_unintended_execution")
        t["integrity"] = flags
    for k, r in rel.items():
        if r["rule_policy"]:
            add(
                "policy_allocation",
                k[1],
                k[0],
                "",
                [],
                detail="rule-attributed, not proven",
                headline="counted",
                pnl_policy=round(pol[k], 2),
            )
        if unk[k]:
            add(
                "unknown_charges",
                k[1],
                k[0],
                "",
                [],
                detail=f"{unk[k]} of {legs[k]} legs",
                headline="gross only",
                legs_unknown=unk[k],
                legs=legs[k],
            )
    for k in rel:
        if k[1] in QUARANTINED_SESSIONS:
            add(
                "quarantined",
                k[1],
                k[0],
                "",
                [],
                detail=QUARANTINED_SESSIONS[k[1]],
                headline="counted",
            )
    # one combined view per strategy-session so impact totals never double-count a fill that
    # is both a duplicate suspect and late/unintended
    if both:
        for x in out:
            if x["kind"] in ("duplicate_suspect", "late_or_unintended_execution"):
                x["pnl_alternative_combined"] = both.get((x["strategy"], x["session"]), 0.0)
    for x in out:
        if x["kind"] in INTEGRITY_CATEGORY:
            x["category"] = INTEGRITY_CATEGORY[x["kind"]]
    by: dict[tuple, dict] = defaultdict(dict)
    for x in out:
        by[(x["strategy"], x["session"])][x["kind"]] = (
            by[(x["strategy"], x["session"])].get(x["kind"], 0) + 1
        )
    for k, r in rel.items():
        r["integrity_exceptions"] = dict(sorted(by.get(k, {}).items()))
        serious = set(r["integrity_exceptions"]) - {"policy_allocation", "unknown_charges"}
        r["integrity_status"] = "exceptions" if serious else "clean"
        r["quarantine"] = QUARANTINED_SESSIONS.get(k[1])
    return out


# ---------------------------------------------------------------- reporting


def buckets(execs: list[dict], d: dict) -> dict:
    """Untagged/claimed executions by reason: count, strategy-allocated and account P&L."""
    acct = defaultdict(float)
    for t in d["account"]["trades"]:
        acct[t["closing_fill"]] += t["realized_pnl"]
    alloc = defaultdict(float)
    for t in d["strategy"]["trades"]:
        if "#" in t["closing_fill"]:
            alloc[t["closing_fill"].split("#")[0]] += t["realized_pnl"]
    out: dict = defaultdict(lambda: {"fills": 0, "strategy_pnl": 0.0, "account_pnl": 0.0})
    for e in execs:
        a = d["attributions"][e["exec_id"]]
        if a["reason"] in ("strategy_tag", "engine_order", "manual_evidence", "manual_ui"):
            continue
        b = out[a["reason"]]
        b["fills"] += 1
        b["strategy_pnl"] += alloc[e["exec_id"]]
        b["account_pnl"] += acct[e["exec_id"]]
    return {
        k: {
            **v,
            "strategy_pnl": round(v["strategy_pnl"], 2),
            "account_pnl": round(v["account_pnl"], 2),
        }
        for k, v in sorted(out.items())
    }


def reliability(execs: list[dict], d: dict) -> list[dict]:
    """Strategy x session labels (executions_complete, attribution_basis)."""
    rows: dict[tuple, dict] = {}

    def row(s, day):
        return rows.setdefault(
            (s, day),
            {
                "strategy": s,
                "session": day,
                "fills_pnl": 0.0,
                "legs": 0,
                "rule_single": 0,
                "rule_policy": 0,
                "unresolved_candidate": [],
                "open_at_session_end": [],
                "account_missing_close": [],
                "overfill": 0,
            },
        )

    for t in d["strategy"]["trades"]:
        r = row(t["strategy"], t["trade_date"])
        r["fills_pnl"] += t["realized_pnl"]
        r["legs"] += 1
    traded = defaultdict(set)
    unres_signed = defaultdict(float)
    for e in execs:
        a, day, k = d["attributions"][e["exec_id"]], _sess(e), _key(e)
        sign = 1.0 if e["side"] == "BUY" else -1.0
        if a["reason"] in ("strategy_tag", "engine_order"):
            traded[(day, k)].add(a["ownership"][9:])
            row(a["ownership"][9:], day)
        elif a["reason"] == "single_holder_close":
            for n, _ in a["allocations"]:
                row(n, day)["rule_single"] += 1
        elif a["reason"] == "policy_allocation":
            for n, _ in a["allocations"]:
                row(n, day)["rule_policy"] += 1
        elif a["reason"] == "unresolved:overfill" and e["raw_strategy"] not in UNTAGGED:
            row(e["raw_strategy"], day)["overfill"] += 1
        elif a["reason"] == "unresolved:product_unverified":
            # flagged on the strategy's session, never carried like CNC
            if e["raw_strategy"] not in UNTAGGED:
                row(e["raw_strategy"], day)
        elif a["ownership"] == "unresolved":
            unres_signed[(day, k)] += sign * e["qty"]
            for c in a["candidates"]:
                row(c["strategy"], day)["unresolved_candidate"].append(
                    f"{e['symbol']} {e['qty']:g} {a['reason'][11:]}"
                )
    sres = defaultdict(float)
    for p in d["strategy"]["residuals"]:
        q = p["open_qty"] * (1 if p["direction"] == "LONG" else -1)
        acct, name = p["account"].split("|", 1)
        k = (p["partition"], (d_mode(execs), acct, p["exchange"], p["symbol"], p["product"]))
        sres[k] += q
        row(name, p["partition"])["open_at_session_end"].append(f"{p['symbol']} {q:g}")
    dres = defaultdict(float)
    for p in d["discretionary"]["residuals"]:
        acct = p["account"].split("|", 1)[0]
        dres[(p["partition"], (d_mode(execs), acct, p["exchange"], p["symbol"], p["product"]))] += (
            p["open_qty"] * (1 if p["direction"] == "LONG" else -1)
        )
    for p in d["account"]["residuals"]:
        acct = p["account"].split("|", 1)[0]
        k = (p["partition"], (d_mode(execs), acct, p["exchange"], p["symbol"], p["product"]))
        q = p["open_qty"] * (1 if p["direction"] == "LONG" else -1)
        if abs(sres[k] + dres[k] + unres_signed[k] - q) < EPS:
            continue  # explained by strategy/discretionary residuals plus listed unresolved fills
        for n in traded[k]:
            row(n, k[0])["account_missing_close"].append(f"{p['symbol']} {q:g}")
    out = []
    for (s, day), r in sorted(rows.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        complete = not (r["open_at_session_end"] or r["account_missing_close"] or r["overfill"])
        basis = (
            "unresolved-present"
            if r["unresolved_candidate"]
            else "rule-attributed-policy"
            if r["rule_policy"]
            else "rule-attributed-single"
            if r["rule_single"]
            else "tag-verified"
        )
        test = day < EVALUATION_START or s in TEST_STRATEGIES
        out.append(
            {
                **r,
                "fills_pnl": round(r["fills_pnl"], 2),
                "executions_complete": complete,
                "attribution_basis": basis,
                "evaluation_scope": "excluded-test" if test else "in-scope",
            }
        )
    return out


def d_mode(execs: list[dict]) -> str:
    return execs[0]["mode"] if execs else ""


def check_invariants(execs: list[dict], d: dict) -> list[str]:
    """Violations (empty list = all invariants hold)."""
    bad = []
    ids = [e["exec_id"] for e in execs]
    if len(set(ids)) != len(ids) or set(d["attributions"]) != set(ids):
        bad.append("I1: every execution must have exactly one attribution")
    views = {
        "strategy": {f["parent"] for f in d["inputs"]["strategy"]},
        "discretionary": {f["parent"] for f in d["inputs"]["discretionary"]},
        "unresolved": {i for i, a in d["attributions"].items() if a["ownership"] == "unresolved"},
    }
    for a_, b_ in (
        ("strategy", "discretionary"),
        ("strategy", "unresolved"),
        ("discretionary", "unresolved"),
    ):
        both = views[a_] & views[b_]
        if both:
            bad.append(
                f"I1: {len(both)} execution(s) in both {a_} and {b_}, e.g. {sorted(both)[:3]}"
            )
    if set().union(*views.values()) != set(ids):
        bad.append("I1: some execution is in no ownership view")
    by = {e["exec_id"]: e for e in execs}
    split = defaultdict(float)
    for f in d["inputs"]["strategy"] + d["inputs"]["discretionary"]:
        split[f["parent"]] += f["qty"]
    for p, q in split.items():
        if abs(q - by[p]["qty"]) > EPS:
            bad.append(f"I2: {p} split qty {q} != execution qty {by[p]['qty']}")
    for name in ("strategy", "discretionary", "account"):
        used = defaultdict(float)
        for lk in d[name]["links"]:
            used[lk["fill_ref"]] += lk["qty_used"]
        for o in d[name]["orphans"]:
            used[o["fill_ref"]] += o["qty"]
        for f in d["inputs"][name]:
            if abs(used[f["id"]] - f["qty"]) > EPS:
                bad.append(f"I3: {name} fill {f['id']} links {used[f['id']]} != qty {f['qty']}")
        for t in d[name]["trades"]:
            if (
                t["product"] == "MIS"
                and session_date(t["opened_at"]).isoformat() != t["trade_date"]
            ):
                bad.append(f"I4: {name} MIS leg {t['symbol']} {t['trade_date']} spans sessions")
    filled = defaultdict(float)
    for f in d["inputs"]["account"]:
        e = by[f["parent"]]
        filled[e["order_id"]] += f["qty"]
        if e["order_qty"] is not None and filled[e["order_id"]] > e["order_qty"] + EPS:
            bad.append(f"I5: order {e['order_id']} overfilled in the accounted set")
    return bad


# ---------------------------------------------------------------- discretionary comparison


def discretionary_input(execs: list[dict], attrs: dict | None = None) -> list[dict]:
    """Manual-state live fills minus those claimed by a strategy (unchanged otherwise)."""
    attrs = attrs or resolve_ownership(execs)
    return [
        e
        for e in execs
        if e["attribution_state"] in DISCRETIONARY_STATES
        and attrs[e["exec_id"]]["ownership"] == "discretionary"
    ]


def compare_discretionary_mis(execs: list[dict]) -> dict:
    """reconstruct + schedule charges over the discretionary set: as-is vs MIS-partitioned."""
    from services.discretionary_charges import allocate_charges

    def fills():
        return [
            {
                "id": e["exec_id"],
                "broker": e["broker"],
                "account": e["account"],
                "order_id": e["order_id"],
                "fill_id": e["fill_id"],
                "symbol": e["symbol"],
                "exchange": e["exchange"],
                "product": e["product"],
                "side": e["side"],
                "qty": e["qty"],
                "price": e["price"],
                "fill_time": e["ts"],
            }
            for e in discretionary_input(execs)
        ]

    def summary(results):
        tr = [t for r in results for t in r["trades"]]
        pos = [p for r in results for p in r["positions"]]
        g = sum(t["realized_pnl"] for t in tr)
        known = sum(t["charges"] for t in tr if t["charges"] is not None)
        unknown = sum(t["charges"] is None for t in tr)
        return {
            "legs": len(tr),
            "positions": len(pos),
            "flat": sum(p["status"] == "FLAT" for p in pos),
            "open": sum(p["status"] == "OPEN" for p in pos),
            "orphans": sum(len(r["orphans"]) for r in results),
            "charges_unknown_legs": unknown,
            "gross": round(g, 2),
            # A leg with an unknown charge is never counted as 0: the sum over the known legs
            # is a labelled subtotal, and the total charges and the net are withheld.
            "charges_known_subtotal": round(known, 2),
            "charges": None if unknown else round(known, 2),
            "net": None if unknown else round(g - known, 2),
        }, {
            (
                t["symbol"],
                str(t["opened_at"]),
                str(t["closed_at"]),
                round(t["closed_quantity"], 6),
                round(t["realized_pnl"], 6),
                None if t["charges"] is None else round(t["charges"], 6),
            )
            for t in tr
        }

    fs = fills()
    whole = reconstruct(fs)
    allocate_charges(whole, {f["id"]: f for f in fs})
    parts = defaultdict(list)
    for f in fs:
        parts[_partition_key(f)].append(f)
    split = []
    for _, p in sorted(parts.items()):
        r = reconstruct(p)
        allocate_charges(r, {f["id"]: f for f in p})
        split.append(r)
    (a, ka), (b, kb) = summary([whole]), summary(split)
    return {"as_is": a, "mis_partitioned": b, "changed_legs": sorted(ka ^ kb, key=str)}


# ---------------------------------------------------------------- old book comparison (Phase 1)


def load_old_closed_trades(path: str | None = None, mode: str = "analyze") -> list[dict]:
    """The OLD mutable strategy book's closed legs (strategy_closed_trades), read-only."""
    path = path or db_path("DATABASE_URL", "sqlite:///db/openalgo.db")
    cols = (
        "id, strategy, symbol, exchange, product, direction, closed_quantity, entry_price, "
        "exit_price, realized_pnl, trade_date, closed_at, opened_at"
    )
    with closing(connect_ro(path)) as con:
        rows = con.execute(
            f"SELECT {cols} FROM strategy_closed_trades WHERE mode = ? ORDER BY id", (mode,)
        ).fetchall()
    names = [c.strip() for c in cols.split(",")]
    return [dict(zip(names, r, strict=True)) for r in rows]


def compare_old(d: dict, old_rows: list[dict]) -> list[dict]:
    """Side by side per (strategy, session): OLD = strategy_closed_trades realized_pnl summed by
    trade_date; NEW = fill-derived legs by close session. Kept in separate old_/new_ columns."""
    rel = {(r["strategy"], r["session"]): r for r in d["reliability"]}
    keys = set(rel)
    old = defaultdict(lambda: [0.0, 0])
    for r in old_rows:
        k = (r["strategy"], r["trade_date"])
        old[k][0] += float(r["realized_pnl"] or 0)
        old[k][1] += 1
        keys.add(k)
    out = []
    for s, day in sorted(keys, key=lambda k: (k[1], k[0])):
        r = rel.get((s, day))
        o_g, o_n = old.get((s, day), (0.0, 0))
        n_g = r["fills_pnl"] if r else 0.0
        out.append(
            {
                "session": day,
                "strategy": s,
                "old_gross": round(o_g, 2),
                "old_rows": o_n,
                "new_gross": round(n_g, 2),
                "new_legs": r["legs"] if r else 0,
                "difference": round(o_g - n_g, 2) + 0.0,
                "new_attribution_basis": r["attribution_basis"] if r else "no-fills",
                "new_executions_complete": r["executions_complete"] if r else None,
                "new_unresolved_count": len(r["unresolved_candidate"]) if r else 0,
            }
        )
    return out


DEFAULT_EVALUATION_START = "2026-09-25"  # first session of the live-written old book (id 1)
OLD_BOOK_START = DEFAULT_EVALUATION_START


def explain_old_differences(
    d: dict, execs: list[dict], old_rows: list[dict], tol: float = 1.0
) -> list[dict]:
    """Every (strategy, session) where old book and fills differ by more than `tol` rupees,
    split per symbol into cause classes with fill/ledger evidence. category: A = old-book
    accounting defect, B = execution/data defect, A_B = old-book defect triggered by an
    execution defect. status 'UNEXPLAINED' when parts do not sum to the difference or any part
    has no class. An explanation never says the underlying issue is fixed."""
    attrs = d["attributions"]
    old_by: dict[tuple, list] = defaultdict(list)
    new_by: dict[tuple, list] = defaultdict(list)
    fills_by: dict[tuple, list] = defaultdict(list)
    own_by: dict[tuple, list] = defaultdict(list)
    for r in old_rows:
        old_by[(r["strategy"], r["trade_date"], r["symbol"])].append(r)
    for t in d["strategy"]["trades"]:
        new_by[(t["strategy"], t["trade_date"], t["symbol"])].append(t)
    for e in execs:
        fills_by[(_sess(e), e["symbol"])].append(e)
        a = attrs[e["exec_id"]]
        names = [n for n, _ in a["allocations"]] or (
            [a["ownership"][9:]] if a["ownership"].startswith("strategy:") else []
        )
        for n in names:
            own_by[(n, _sess(e), e["symbol"])].append(e)
    resid = {
        (p["account"].split("|", 1)[1], p["partition"], p["symbol"]): p
        for p in d["strategy"]["residuals"]
    }
    dup_keys = {
        (x["strategy"], x["session"], x["symbol"])
        for x in d.get("integrity", ())
        if x["kind"] in ("duplicate_suspect", "overfill")
    }
    sess_of = lambda v: session_date_of(_ts(v))  # noqa: E731
    by_pair: dict[tuple, list] = defaultdict(list)
    for r in old_rows:
        by_pair[(r["strategy"], r["symbol"])].append(r)

    def root(r):  # follow the old book's own reversals back to the first stale leg
        seen = set()
        while r["id"] not in seen:
            seen.add(r["id"])
            t = _ts(r["opened_at"])
            par = [
                q
                for q in by_pair[(r["strategy"], r["symbol"])]
                if q["id"] != r["id"]
                and q["closed_at"]
                and abs((_ts(q["closed_at"]) - t).total_seconds()) < 2
                and str(q["opened_at"]) < str(r["opened_at"])
            ]
            if not par:
                return r
            r = par[0]
        return r

    def b_root(strategy, symbol, session):
        if (strategy, session, symbol) in resid:
            return "position left open at session end in the fills"
        for e in fills_by[(session, symbol)]:
            a = attrs[e["exec_id"]]
            if a["ownership"] == "unresolved" and strategy in [
                c["strategy"] for c in a["candidates"]
            ]:
                return f"unresolved fill {e['exec_id']} ({a['reason']})"
        return None

    def ref(e):
        return (
            f"{e['exec_id']}/ord {e['order_id']} {e['side']} {e['qty']:g}@{e['price']} "
            f"{str(e['ts'])[11:19]} tag='{e['raw_strategy']}' {attrs[e['exec_id']]['reason']}"
        )

    def part(s, day, sym):
        R, L = old_by[(s, day, sym)], new_by[(s, day, sym)]
        own = own_by[(s, day, sym)]
        allf = fills_by[(day, sym)]
        o = sum(float(r["realized_pnl"] or 0) for r in R)
        n = sum(t["realized_pnl"] for t in L)
        stale = [
            r
            for r in R
            if r["product"] == "MIS" and r["opened_at"] and sess_of(r["opened_at"]) < day
        ]
        over = [
            e
            for e in allf
            if attrs[e["exec_id"]]["reason"] == "unresolved:overfill" and e["raw_strategy"] == s
        ]
        rule = [
            e
            for e in own
            if attrs[e["exec_id"]]["reason"] in ("single_holder_close", "policy_allocation")
        ]
        unres = [
            e
            for e in allf
            if attrs[e["exec_id"]]["ownership"] == "unresolved"
            and attrs[e["exec_id"]]["reason"] != "unresolved:overfill"
            and s
            in [c["strategy"] for c in attrs[e["exec_id"]]["candidates"]] + [e["raw_strategy"]]
        ]
        late = [r for r in R if r["closed_at"] and sess_of(r["closed_at"]) > day]
        late_no_fill = late and not any(
            e["symbol"] == sym for r in late for e in fills_by[(sess_of(r["closed_at"]), sym)]
        )
        cat, why = "A", None
        if stale:
            cls = "stale_leg_across_sessions"
            roots = []
            for r in stale:
                r0 = root(r)
                b = b_root(s, sym, sess_of(r0["opened_at"]))
                roots.append(
                    f"old#{r['id']} root old#{r0['id']} opened {sess_of(r0['opened_at'])}"
                    + (f": {b}" if b else ": untagged close not booked")
                )
                if b:
                    cat = "A_B"
            why = "; ".join(roots)
        elif over and R:
            cls, cat, why = "overfill", "B", "; ".join(ref(e) for e in over)
        elif rule:
            cls = "untagged_square_off_not_booked"
            cat = "A_B" if (s, day, sym) in dup_keys else "A"
            why = "; ".join(ref(e) for e in rule)
        elif unres:
            cls, cat, why = "unresolved_fill", "B", "; ".join(ref(e) for e in unres)
        elif late_no_fill:
            cls, cat = "ledger_row_no_fill", "A_B"
            why = "; ".join(
                f"old#{r['id']} closed {r['closed_at']} (session {sess_of(r['closed_at'])}, no fill) booked to {day}"
                for r in late
            )
        elif R and not own:
            cls, why = "ledger_row_no_fill", "; ".join(f"old#{r['id']}" for r in R)
        elif (s, day, sym) in dup_keys and (s, day, sym) in resid:
            cls, cat = "old_book_dropped_fills", "B"
            why = "duplicate suspects kept by fills; " + "; ".join(ref(e) for e in own[:6])
        elif L and not R:
            cls, why = "ledger_rows_missing", "old book has no row"
        else:
            cls, cat, why = "other", "?", f"old {o:.2f} new {n:.2f}"
        if day < OLD_BOOK_START and cls in ("ledger_rows_missing", "other"):
            cls, cat = "pre_ledger_backfill", "A"
            why = "old book started 2026-09-25; earlier rows are a later backfill"
        unexplained = cls == "other" or (cls == "ledger_rows_missing" and day >= OLD_BOOK_START)
        return {
            "symbol": sym,
            "old": round(o, 2),
            "new": round(n, 2),
            "diff": round(o - n, 2),
            "cause": cls,
            "category": cat,
            "unexplained": unexplained,
            "evidence": why,
        }

    out = []
    for c in compare_old(d, old_rows):
        if abs(c["difference"]) <= tol:
            continue
        s, day = c["strategy"], c["session"]
        syms = sorted({k[2] for k in list(old_by) + list(new_by) if k[0] == s and k[1] == day})
        parts = [p for p in (part(s, day, x) for x in syms) if abs(p["diff"]) >= 0.005]
        bad = abs(sum(p["diff"] for p in parts) - c["difference"]) > 0.02 or any(
            p["unexplained"] for p in parts
        )
        out.append({**c, "status": "UNEXPLAINED" if bad else "explained", "parts": parts})
    return out


# ---------------------------------------------------------------- strategy P&L pages (flagged)

PAGE_FLAG = "STRATEGY_PNL_FILL_ACCOUNTING"  # default off; paper (analyze) pages only
_PAGE_CACHE_TTL_S = 300.0
_page_lock = threading.Lock()
_page_cache: dict = {}


def page_source_enabled(mode: str | None) -> bool:
    """True only in analyze mode with STRATEGY_PNL_FILL_ACCOUNTING set truthy (default off).
    Live, Flow and discretionary never read this source."""
    flag = os.getenv(PAGE_FLAG, "false").strip().lower() in ("1", "true", "yes", "on")
    return flag and mode == "analyze"


def _page_signature(path: str) -> tuple:
    with closing(connect_ro(path)) as con:
        return con.execute(
            "SELECT (SELECT COUNT(*) FROM sandbox_trades), (SELECT MAX(id) FROM sandbox_trades), "
            "(SELECT COUNT(*) FROM sandbox_orders), "
            "(SELECT TOTAL(LENGTH(strategy)) FROM sandbox_orders)"
        ).fetchone()


def page_derivation(path: str | None = None, charges: str = "sandbox_recorded") -> dict:
    """Paper derivation for the pages, one per charges view, cached until the fills change (or
    5 minutes). Read-only."""
    path = path or db_path("SANDBOX_DATABASE_URL", "sqlite:///db/sandbox.db")
    sig = (path, _page_signature(path))
    now = time.monotonic()
    with _page_lock:
        c = _page_cache.get(charges)
        if c and c["sig"] == sig and now - c["at"] < _PAGE_CACHE_TTL_S:
            return c["d"]
        d = derive(load_paper(path), charges)
        _page_cache[charges] = {"sig": sig, "at": now, "d": d}
        return d


def _iso(v) -> str | None:
    return v.isoformat() if hasattr(v, "isoformat") else (str(v) if v else None)


def session_date_of(ts: datetime) -> str:
    return session_date(ts).isoformat()


def _leg_key(t: dict) -> tuple:
    """One leg's identity, the same in every charges view of one set of fills."""
    return (t["account"], t["closing_fill"], t.get("position_seq"), t["closed_quantity"])


def page_rows(d: dict, estimated: dict | None = None) -> list[dict]:
    """Fill-derived paper legs in the shape of strategy_book_db.get_closed_trades (oldest first),
    plus source/exit_reason/integrity keys. Test sessions are excluded as in evaluation.

    The broker is the fills' own (``sandbox``), never the logged-in one, so the same fills give
    the same rows in every session. ``charges`` is the recorded debit (None when unknown, D2).
    ``estimated_charges``, ``estimated_charges_source`` and ``estimated_charges_effective_from``
    come from ``estimated`` (the ``flattrade_schedule`` derivation of the same fills): a separate,
    labelled scenario, never mixed into ``charges``.
    ``session_executions_complete`` and ``session_attribution_basis`` are the strategy-session's
    reliability labels, which the verdict reads to leave incomplete and policy-allocated sessions
    out (money totals keep them)."""
    rel = {(r["strategy"], r["session"]): r for r in d["reliability"]}
    est = {_leg_key(t): t for t in (estimated or {}).get("strategy", {}).get("trades", ())}
    rows = []
    for t in d["strategy"]["trades"]:
        if t["trade_date"] < EVALUATION_START or t["strategy"] in TEST_STRATEGIES:
            continue
        r = rel.get((t["strategy"], t["trade_date"]), {})
        e = est.get(_leg_key(t), {})
        rows.append(
            {
                "strategy": t["strategy"],
                "symbol": t["symbol"],
                "exchange": t["exchange"],
                "product": t["product"],
                "mode": "analyze",
                "direction": t["direction"],
                "broker": t["broker"],
                "closed_quantity": float(t["closed_quantity"]),
                "entry_price": float(t["entry_price"]),
                "exit_price": float(t["exit_price"]),
                "realized_pnl": float(t["realized_pnl"]),
                "trade_date": t["trade_date"],
                "closed_at": _iso(t["closed_at"]),
                "opened_at": _iso(t["opened_at"]),
                "source": "fill-derived",
                "charges": t.get("charges"),
                "charges_source": t.get("charges_source"),
                **(
                    {
                        "charges_exact_part": t.get("charges_exact_part"),
                        "charges_estimated_part": t.get("charges_estimated_part"),
                    }
                    if t.get("charges_source") == ESTIMATE_SOURCE
                    else {}
                ),
                "estimated_charges": e.get("charges"),
                "estimated_charges_source": e.get("charges_source"),
                "estimated_charges_effective_from": e.get("charges_effective_from"),
                "exit_reason": t["exit_reason"],
                "integrity": list(t.get("integrity", ())),
                "session_executions_complete": r.get("executions_complete"),
                "session_attribution_basis": r.get("attribution_basis"),
            }
        )
    return sorted(rows, key=lambda r: (r["trade_date"], r["closed_at"] or ""))


def page_charges_view() -> str:
    """The charges view the pages read: recorded charges plus typical estimates for fills with
    none (default), or recorded charges only when the switch is off."""
    return "sandbox_recorded_estimated" if estimate_unknown_enabled() else "sandbox_recorded"


def page_closed_trades(path: str | None = None) -> list[dict]:
    """The page rows (see page_rows) from the cached derivations. A read failure degrades to an
    empty history, as get_closed_trades does; data_quality reports it. When only the estimated
    view fails, the rows keep their recorded charges and carry no estimate."""
    try:
        d = page_derivation(path, page_charges_view())
    except Exception:
        logger.exception("Fill-derived closed trades unavailable")
        return []
    try:
        estimated = page_derivation(path, "flattrade_schedule")
    except Exception:
        logger.exception("Estimated charges for the fill-derived closed trades unavailable")
        estimated = None
    return page_rows(d, estimated)


def page_legs(session: str, path: str | None = None) -> list[dict]:
    """Current-session legs in the shape of strategy_book_db.get_strategy_legs (analyze):
    realized_pnl is all-time per leg key, today_realized_pnl this session; open quantity from
    the fills (MIS within the session, CNC/NRML carried). Only legs filled this session.
    A read failure raises StrategyBookUnavailable, as get_strategy_legs does (never a zero)."""
    try:
        d = page_derivation(path)
    except Exception as exc:
        from database.strategy_book_db import StrategyBookUnavailable

        raise StrategyBookUnavailable(f"fill-derived paper source unreadable: {exc}") from exc
    legs: dict[tuple, dict] = {}

    def leg(k):
        return legs.setdefault(
            k,
            {
                "strategy": k[0],
                "symbol": k[1],
                "exchange": k[2],
                "product": k[3],
                "mode": "analyze",
                "quantity": 0.0,
                "average_price": 0.0,
                "realized_pnl": 0.0,
                "today_realized_pnl": 0.0,
                "trade_date": None,
                "updated_at": None,
                "source": "fill-derived",
            },
        )

    for t in d["strategy"]["trades"]:
        g = leg((t["strategy"], t["symbol"], t["exchange"], t["product"]))
        g["realized_pnl"] += t["realized_pnl"]
        if t["trade_date"] == session:
            g["today_realized_pnl"] += t["realized_pnl"]
    open_pos = [p for p in d["strategy"]["residuals"] if p["partition"] == session]
    for p in open_pos + d["strategy"]["positions"]:  # MIS open this session; CNC/NRML carried
        g = leg((p["account"].split("|", 1)[1], p["symbol"], p["exchange"], p["product"]))
        g["quantity"] = p["open_qty"] * (1 if p["direction"] == "LONG" else -1)
        g["average_price"] = float(p["avg_entry"])
    last: dict[tuple, datetime] = {}
    for f in d["inputs"]["strategy"]:
        k = (f["account"].split("|", 1)[1], f["symbol"], f["exchange"], f["product"])
        if k not in last or f["fill_time"] > last[k]:
            last[k] = f["fill_time"]
    for k, g in legs.items():
        if k in last:
            g["trade_date"] = session_date_of(last[k])
            g["updated_at"] = last[k].isoformat()
    return [g for g in legs.values() if g["trade_date"] == session]


SESSION_CATEGORIES = (
    "tag-verified",
    "single-holder",
    "policy-allocated",
    "incomplete-or-integrity",
)
SESSION_REASONS = (
    "quarantined",
    "unresolved",
    "overfill",
    "duplicate-suspect",
    "late-or-unintended",
    "missing-execution",
    "no-price",
)


def _session_reliability(r: dict, ex: list[dict]) -> tuple[str, list[str]]:
    """One category per strategy-session plus its reason chips. Unknown charges are a separate
    neutral note, never a reliability failure by itself."""
    kinds = {x["kind"] for x in ex}
    reasons = [
        chip
        for chip, kind in (
            ("quarantined", "quarantined"),
            ("unresolved", "unresolved_attribution"),
            ("overfill", "overfill"),
            ("duplicate-suspect", "duplicate_suspect"),
            ("late-or-unintended", "late_or_unintended_execution"),
            ("missing-execution", "missing_execution"),
            ("no-price", "no_price_or_qty"),
            ("product-unverified", "product_unverified"),
        )
        if kind in kinds
    ]
    if reasons or not r["executions_complete"]:
        return "incomplete-or-integrity", reasons
    return {
        "rule-attributed-policy": "policy-allocated",
        "rule-attributed-single": "single-holder",
    }.get(r["attribution_basis"], "tag-verified"), []


NET_NOTE_CHARGES_UNKNOWN = "net n/a (charges unknown)"
NET_NOTE_NO_CLOSED_TRADES = "net n/a (no closed trades: open or incomplete positions)"
SESSIONS_WITH_FILLS = "strategy sessions with fills in the window, assessed or not"


def data_quality(
    start: str, end: str, strategies: list[str] | None = None, path: str | None = None
) -> dict:
    """The page's data-quality block for the paper window [start, end]: one reliability
    category per strategy-session (with reason chips), the P&L split by attribution basis,
    and per-strategy counts of sessions per category. Test strategies stay excluded; sessions
    before DEFAULT_EVALUATION_START stay visible, marked outside the default window.

    Charge fields: ``unknown_charge_fills`` counts fills that are neither recorded nor priceable.
    ``estimated_charge_fills`` counts fills priced with the typical Sandbox estimate: any fill
    whose recorded charge is not above 0 (including fills whose Sandbox charges were deliberately
    zero) when the estimate view is on; there is no date cutoff. ``known_charges`` (per session)
    and ``known_charges_exact`` (the strategy total behind ``charges.known_charges``) are the
    charges of the legs that have a charge, and so INCLUDE estimated amounts when the estimate
    view is on; ``estimated_charges`` is the estimated part alone."""
    try:
        d = page_derivation(path, page_charges_view())
    except Exception as exc:
        logger.exception("Fill-derived data quality unavailable")
        return {"source": "fill-derived", "mode": "analyze", "error": str(exc), "strategies": []}
    rel = [
        r
        for r in d["reliability"]
        if start <= r["session"] <= end
        and r["evaluation_scope"] == "in-scope"
        and (not strategies or r["strategy"] in strategies)
    ]
    exc = defaultdict(list)
    for x in d["integrity"]:
        exc[(x["strategy"], x["session"])].append(x)
    legs = defaultdict(list)
    for t in d["strategy"]["trades"]:
        legs[(t["strategy"], t["trade_date"])].append(t)
    fills: dict[tuple, dict] = defaultdict(dict)  # (strategy, session) -> exec id -> charge known
    for f in d["inputs"]["strategy"]:
        k = (f["account"].split("|", 1)[1], session_date_of(f["fill_time"]))
        fills[k][f["parent"]] = (
            "exact"
            if f["rec_charge"] is not None
            else ("estimated" if f.get("est_charge") is not None else "unknown")
        )
    keep = (
        "kind",
        "category",
        "session",
        "symbol",
        "detail",
        "headline",
        "pnl_headline",
        "pnl_alternative",
        "pnl_alternative_combined",
    )
    out = []
    for name in sorted({r["strategy"] for r in rel}):
        sess, examples = [], []
        counts = dict.fromkeys(SESSION_CATEGORIES, 0)
        tot: dict[str, float] = defaultdict(float)
        for r in (r for r in rel if r["strategy"] == name):
            k = (name, r["session"])
            lg, ex, fk = legs[k], exc[k], fills[k]
            cat, reasons = _session_reliability(r, ex)
            counts[cat] += 1
            unres = [x for x in ex if x["kind"] == "unresolved_attribution"]
            known = [t for t in lg if t["charges"] is not None]
            split = defaultdict(float)
            for t in lg:
                split[t["exit_reason"]] += t["realized_pnl"]
            unknown_f = sum(v == "unknown" for v in fk.values())
            estimated_f = sum(v == "estimated" for v in fk.values())
            known_sum = sum(t["charges"] for t in known)
            charges_unknown = bool(unknown_f) or len(known) != len(lg)
            row = {
                "session": r["session"],
                "reliability": cat,
                "reasons": reasons,
                "in_default_window": r["session"] >= DEFAULT_EVALUATION_START,
                "quarantine": r.get("quarantine"),
                "gross": r["fills_pnl"],
                "pnl_tag_verified": round(split["strategy_tag"], 2),
                "pnl_single_holder": round(split["single_holder_close"], 2),
                "pnl_policy_allocated": round(split["policy_allocation"], 2),
                "legs": len(lg),
                "executions_complete": r["executions_complete"],
                "attribution_basis": r["attribution_basis"],
                "integrity_exceptions": r["integrity_exceptions"],
                "unresolved_count": len(unres),
                "unresolved_rupees": round(sum(x.get("account_pnl", 0.0) for x in unres), 2),
                "fills": len(fk),
                "unknown_charge_fills": unknown_f,
                "estimated_charge_fills": estimated_f,
                "known_charges": rupees(known_sum),
                "net": net_rupees(r["fills_pnl"], known_sum)
                if lg and not charges_unknown
                else None,
                # Why net is withheld: an unknown charge, or fills with no closed trade (the
                # session's positions are open or its executions incomplete).
                "charges_note": NET_NOTE_CHARGES_UNKNOWN
                if charges_unknown
                else (NET_NOTE_NO_CLOSED_TRADES if not lg else None),
            }
            sess.append(row)
            for key in (
                "gross",
                "pnl_tag_verified",
                "pnl_single_holder",
                "pnl_policy_allocated",
                "legs",
                "unresolved_count",
                "unresolved_rupees",
                "fills",
                "unknown_charge_fills",
                "estimated_charge_fills",
                "known_charges",
            ):
                tot[key] += row[key]
            tot["known_charges_exact"] += known_sum
            tot["charges_estimated_part"] += sum(t.get("charges_estimated_part") or 0.0 for t in lg)
            tot["policy_legs"] += sum(t["exit_reason"] == "policy_allocation" for t in lg)
            for x in ex:
                if x["kind"] in (
                    "duplicate_suspect",
                    "overfill",
                    "late_or_unintended_execution",
                    "no_price_or_qty",
                    "product_unverified",
                ):
                    examples.append(
                        {
                            **{k_: x.get(k_) for k_ in keep},
                            "order_ids": x["order_ids"],
                            "exec_ids": x["exec_ids"],
                        }
                    )
        all_known = not tot["unknown_charge_fills"] and all(r_["net"] is not None for r_ in sess)
        unknown_sessions = sum(r_["charges_note"] == NET_NOTE_CHARGES_UNKNOWN for r_ in sess)
        open_sessions = sum(r_["charges_note"] == NET_NOTE_NO_CLOSED_TRADES for r_ in sess)
        if all_known:
            net_note = None
        elif unknown_sessions or tot["unknown_charge_fills"]:
            net_note = NET_NOTE_CHARGES_UNKNOWN
        else:
            net_note = (
                f"net n/a (open or incomplete positions on {open_sessions} "
                f"session{'' if open_sessions == 1 else 's'})"
            )
        out.append(
            {
                "strategy": name,
                "session_counts": counts,
                "sessions_total": len(sess),
                "sessions_definition": SESSIONS_WITH_FILLS,
                "fully_reliable_sessions": counts["tag-verified"],
                "outside_default_window_sessions": sum(not r_["in_default_window"] for r_ in sess),
                "gross": rupees(tot["gross"]),
                "pnl_tag_verified": round(tot["pnl_tag_verified"], 2),
                "pnl_single_holder": round(tot["pnl_single_holder"], 2),
                "pnl_policy_allocated": round(tot["pnl_policy_allocated"], 2),
                "incomplete_sessions": [
                    r_["session"] for r_ in sess if not r_["executions_complete"]
                ],
                "unresolved": {
                    "count": int(tot["unresolved_count"]),
                    "rupees": round(tot["unresolved_rupees"], 2),
                },
                "policy_allocation": {
                    "rupees": round(tot["pnl_policy_allocated"], 2),
                    "legs": int(tot["policy_legs"]),
                    "share_of_legs": round(tot["policy_legs"] / tot["legs"], 4)
                    if tot["legs"]
                    else 0.0,
                    "label": "policy allocation (quantity rule), not proven ownership",
                },
                "integrity_exceptions": examples,
                "charges": {
                    "basis": "sandbox_recorded",
                    "fills": int(tot["fills"]),
                    "unknown_fills": int(tot["unknown_charge_fills"]),
                    "unknown_share": round(tot["unknown_charge_fills"] / tot["fills"], 4)
                    if tot["fills"]
                    else 0.0,
                    "estimated_fills": int(tot["estimated_charge_fills"]),
                    "estimated_charges": rupees(tot["charges_estimated_part"]),
                    "estimate_note": ESTIMATE_LABEL_NOTE if tot["estimated_charge_fills"] else None,
                    "known_charges": rupees(tot["known_charges_exact"]),
                    "net": net_rupees(tot["gross"], tot["known_charges_exact"])
                    if all_known
                    else None,
                    "net_note": net_note,
                },
                "sessions": sess,
            }
        )
    return {
        "source": "fill-derived",
        "mode": "analyze",
        "start": start,
        "end": end,
        "rule_version": RULE_VERSION,
        "default_evaluation_start": DEFAULT_EVALUATION_START,
        "excluded": f"test strategies {', '.join(TEST_STRATEGIES)} and sessions before "
        f"{EVALUATION_START}",
        "strategies": out,
    }


def _rows_for(d: dict, day=None, since=None, strategy=None) -> list[dict]:
    return [
        r
        for r in d["reliability"]
        if (day is None or r["session"] == day)
        and (since is None or r["session"] >= since)
        and (strategy is None or r["strategy"] == strategy)
    ]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m services.fill_accounting")
    ap.add_argument("--mode", choices=("analyze", "live"), default="analyze")
    ap.add_argument("--day")
    ap.add_argument("--since")
    ap.add_argument("--strategy")
    ap.add_argument("--charges", choices=CHARGE_VIEWS, default="sandbox_recorded")
    ap.add_argument("--format", choices=("text", "json", "csv"), default="text")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--db", help="override the SQLite path (tests)")
    ap.add_argument("--compare-old", action="store_true", help="side by side with the old book")
    ap.add_argument("--old-db", help="override the openalgo.db path for --compare-old (tests)")
    ap.add_argument(
        "--explain",
        action="store_true",
        help="with --compare-old: classify every difference; exit 3 if any is unexplained",
    )
    ap.add_argument("--out", help="write the report to this file instead of stdout")
    args = ap.parse_args(argv)
    execs = load_paper(args.db) if args.mode == "analyze" else load_live(args.db)
    d = derive(execs, args.charges)
    if args.compare_old:
        old = load_old_closed_trades(args.old_db, args.mode)
        keep = lambda r: (  # noqa: E731
            (args.day is None or r["session"] == args.day)
            and (args.since is None or r["session"] >= args.since)
            and (args.strategy is None or r["strategy"] == args.strategy)
        )
        cmp_rows = [r for r in compare_old(d, old) if keep(r)]
        out = open(args.out, "w", newline="") if args.out else sys.stdout  # noqa: SIM115
        try:
            if args.explain:
                diffs = [x for x in explain_old_differences(d, execs, old) if keep(x)]
                bad = [x for x in diffs if x["status"] == "UNEXPLAINED"]
                report = {
                    "summary": {
                        "strategy_sessions": len(cmp_rows),
                        "old_gross": round(sum(r["old_gross"] for r in cmp_rows), 2),
                        "new_gross": round(sum(r["new_gross"] for r in cmp_rows), 2),
                        "matching_within_rs1": len(cmp_rows) - len(diffs),
                        "differing": len(diffs),
                        "unexplained": len(bad),
                    },
                    "comparison": cmp_rows,
                    "differences": diffs,
                }
                json.dump(report, out, indent=1, default=str)
                print(
                    "compare-old: {strategy_sessions} strategy-sessions, {differing} differ, "
                    "{unexplained} unexplained".format(**report["summary"]),
                    file=sys.stderr,
                )
                return 3 if bad else 0
            if args.format == "json":
                json.dump(cmp_rows, out, indent=1)
            else:
                w = csv.DictWriter(out, fieldnames=list(cmp_rows[0]) if cmp_rows else ["session"])
                w.writeheader()
                w.writerows(cmp_rows)
            return 0
        finally:
            if args.out:
                out.close()
    rows = _rows_for(d, args.day, args.since, args.strategy)
    legs = [
        t
        for t in d["strategy"]["trades"]
        if (args.day is None or t["trade_date"] == args.day)
        and (args.since is None or t["trade_date"] >= args.since)
        and (args.strategy is None or t["strategy"] == args.strategy)
    ]
    summary = {
        "executions": len(execs),
        "strategy_sessions": len(rows),
        "buckets": d["buckets"],
        "legs": len(legs),
        "gross": round(sum(t["gross"] for t in legs), 2),
        "charges_unknown_legs": sum(t["charges_basis"] == "unknown" for t in legs),
        "charges_known": round(sum(t["charges"] for t in legs if t["charges"] is not None), 2),
        "charges_view": args.charges,
    }
    if args.mode == "live":
        summary["discretionary_mis_comparison"] = compare_discretionary_mis(execs)
    bad = check_invariants(execs, d) if args.check else []
    if args.format == "json":
        json.dump(
            {"summary": summary, "reliability": rows, "invariant_violations": bad},
            sys.stdout,
            default=str,
            indent=1,
        )
    elif args.format == "csv":
        w = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]) if rows else ["strategy"])
        w.writeheader()
        for r in rows:
            w.writerow({k: "; ".join(v) if isinstance(v, list) else v for k, v in r.items()})
    else:
        print(json.dumps(summary, default=str, indent=1))
        for r in rows:
            flags = [
                f
                for f in ("open_at_session_end", "account_missing_close", "unresolved_candidate")
                if r[f]
            ] + (["overfill"] if r["overfill"] else [])
            print(
                f"{r['session']} {r['strategy']:<28} {r['fills_pnl']:>12.2f} "
                f"complete={r['executions_complete']} basis={r['attribution_basis']} "
                f"{r['evaluation_scope']} {' '.join(flags)}"
            )
    if args.check:
        print(f"\ninvariants: {'OK' if not bad else 'VIOLATED'}", file=sys.stderr)
        for b in bad:
            print("  " + b, file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
