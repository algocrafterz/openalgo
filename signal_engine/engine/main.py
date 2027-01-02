"""Entry point and pipeline orchestration for the signal engine."""

import asyncio
import contextvars
import math
import os
import sqlite3
import sys

# `python -m signal_engine.engine.main` loads this file as `__main__` and nothing registers it under its own
# name, so tracker.py's lazy `from signal_engine.engine.main import ...` would load a SECOND copy of it with
# its own empty tracker, exit locks and risk engine (2026-11-25). Alias it before any import below
# can reach back into this module.
if __name__ == "__main__":
    sys.modules["signal_engine.engine.main"] = sys.modules["__main__"]
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace

from loguru import logger

from signal_engine.engine import executor as _executor
from signal_engine.intake import freshness
from signal_engine.engine import hold_telegram, order_reconcile, orphan_config, orphan_watch, startup
from signal_engine.engine.api_client import (
    MarginAPIError,
    cancel_order,
    entry_mode_max_age,
    fetch_available_capital,
    fetch_funds_available,
    fetch_margin,
    fetch_order_fill_price,
    fetch_order_status,
    fetch_orderbook,
    fetch_positionbook,
    fetch_realised_pnl,
    fetch_trading_mode,
)
from signal_engine.common.config import (
    eod_time_for,
    multi_tp_active,
    resolved_product,
    runner_sl_buffer,
    settings,
)
from signal_engine.engine import db as _db
from signal_engine.engine.db import (
    EXIT_ENTRY_REJECTED_SLIPPAGE,
    EXIT_ENTRY_REJECTED_STOP_BREACHED,
    EXIT_ENTRY_REJECTED_TP_OVERSHOT,
    fetch_all_open_positions,
    fetch_entry_fill_directions,
    fetch_last_entry_trade,
    fetch_order_ids_today,
    save,
    save_declined,
    save_execution_exit,
    save_late_partial_leg,
    update_entry_fill,
)
from signal_engine.engine.executor import (
    UNRESOLVED_BROKER_IDENTITIES,
    UNRESOLVED_STARTUP_KEYS,
    unresolved_identity_key,
    adopted_stop_level,
    build_exit_order,
    build_order,
    cancel_live_protective_orders,
    is_mis_eod_leg,
    log_unknown_product_once,
    place_sl_order,
    route_refusal,
    sandbox_stop_rules,
    send_bracket_legs,
    send_order,
    stop_outcome_unknown,
    validate_order_scope_config,
)
from signal_engine.common.logger_setup import setup_logger
from signal_engine.engine.models import Direction, OrderStatus, Signal, TradeResult, ValidationStatus
from signal_engine.intake.normalizer import normalize
from signal_engine.intake.parser import parse
from signal_engine.pipeline import single_source
from signal_engine.engine.risk_store import RISK_DB_PATH, RiskStore
from signal_engine.engine.runtime import build_risk_engine
from signal_engine.strategy_core import trade_policy
from signal_engine.common.timeutils import IST
from signal_engine.engine.tracker import (
    PositionTracker,
    TrackedPosition,
    _compute_r,
    describe_entry_fill,
    describe_kept_stop,
    flag_entry_exposure,
    leg_pnl,
)
from signal_engine.intake.validator import validate

_OPENALGO_DB = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(__file__)), "..", "db", "openalgo.db"))


def _is_be_series(symbol: str, exchange: str) -> bool:
    """Return True if the symbol is in the T2T (BE) series — MIS trading not allowed.

    Queries the symtoken table for the broker-side symbol name. A brsymbol ending
    in '-BE' (e.g. 'ZODIAC-BE') is in NSE's Trade-to-Trade segment and cannot be
    traded MIS at any Indian broker.

    Fails open on any DB error so a bad lookup never silently blocks a valid trade.
    """
    try:
        conn = sqlite3.connect(_OPENALGO_DB, timeout=3)
        row = conn.execute(
            "SELECT brsymbol FROM symtoken WHERE symbol = ? AND exchange = ? LIMIT 1",
            (symbol, exchange),
        ).fetchone()
        conn.close()
        if row:
            return str(row[0]).endswith("-BE")
    except Exception as e:
        logger.warning(f"BE series check failed for {symbol}: {e} — allowing trade")
    return False


# Persistent risk counter store (keyed by mode + date, survives restarts)
_risk_store = RiskStore(RISK_DB_PATH)

# Global risk engine instance (counters restored from store on startup)
risk_engine = build_risk_engine(_risk_store)

# Global position tracker
tracker = PositionTracker(risk_engine, poll_interval=settings.poll_interval)

# Per-position exit locks to serialize concurrent TP signal processing.
# TradingView fires all TP alerts that hit in the same bar simultaneously at bar close.
# Telethon dispatches each as a separate asyncio task, so without locking both handlers
# find the same open position and place duplicate exit/SL orders.
_exit_locks: dict[str, asyncio.Lock] = {}

# Last operator alert about a chart "SL HIT" that the broker did not confirm, per position
# (time.monotonic()); one alert per position per _SL_HIT_UNPROVEN_ALERT_INTERVAL_S.
_sl_hit_unproven_alerted: dict[str, float] = {}
_SL_HIT_UNPROVEN_ALERT_INTERVAL_S = 600.0


#: Set by the time exit around its close: a callable returning the seconds left before the
#: pass's hard deadline. _send_exit_with_retries begins no new attempt it cannot finish in
#: that time and shortens its wait to it. None (every other caller) changes nothing.
_exit_time_left: contextvars.ContextVar = contextvars.ContextVar("exit_time_left", default=None)

#: True while the EOD pass sends a leg's exit: exactly one send attempt, no resend, no replacement.
_exit_single_attempt: contextvars.ContextVar = contextvars.ContextVar("exit_single_attempt", default=False)

#: Message of the result _send_exit_with_retries returns when the time exit's deadline leaves no
#: time for even one send. Nothing was sent; the time exit reads it as "not closed in time".
DEADLINE_NOT_SENT = "not sent: the time exit's deadline is too near"


def _exit_lock_key(symbol: str, strategy: str) -> str:
    return f"{symbol}:{strategy}"


def _get_exit_lock(symbol: str, strategy: str) -> asyncio.Lock:
    key = _exit_lock_key(symbol, strategy)
    if key not in _exit_locks:
        _exit_locks[key] = asyncio.Lock()
    return _exit_locks[key]


def _release_exit_lock(symbol: str, strategy: str) -> None:
    """Drop a closed position's lock.

    Nothing used to remove these, and the key space is "any NSE symbol" - BreakingTrade
    scans the whole F&O list, so a long session accumulates one Lock per name it ever
    touched. Small each, but unbounded is unbounded, and sessions now survive failures that
    used to end the process.

    A HELD lock is never dropped: another task is inside it, and removing the entry would let
    the next exit for that position take a fresh lock and run concurrently - exactly the
    duplicate-order race the lock exists to prevent. It is released on the next call instead.
    """
    key = _exit_lock_key(symbol, strategy)
    lock = _exit_locks.get(key)
    if lock is None or lock.locked():
        return
    del _exit_locks[key]


async def adjust_qty_for_margin(signal, raw_qty: int, live_capital: float) -> int:
    """Check whether risk-based qty fits within available broker margin.

    For NSE/BSE equity: SpanCalc doesn't support equity. Estimates margin as
    qty * entry * mis_margin_pct (20% for Flattrade). If the full-risk qty doesn't
    fit in live_capital, returns 0 (binary reject — never scales down). Scaled
    positions risk less than 1% and produce dwarf profits not worth commission cost.

    For derivatives (NFO etc.): queries SpanCalc API for exact margin. Scales down if
    actual margin > live_capital. Raises MarginAPIError on persistent API failure.

    Note: sizing uses day-start capital (equal risk weighting). This check uses live_capital
    as a safety floor only — it prevents broker rejections, not sizing adjustments.

    Returns raw_qty if margin check passes, or 0 if the trade cannot be taken at full size.
    """
    exchange = signal.exchange or settings.exchange
    if exchange in ("NSE", "BSE"):
        return _equity_margin_qty(signal, raw_qty, live_capital)
    return await _derivative_margin_qty(signal, raw_qty, live_capital)


def _equity_margin_qty(signal, raw_qty: int, live_capital: float) -> int:
    """Estimate equity MIS margin and reject outright if the full size does not fit.

    SpanCalc only supports derivatives, so equity margin is estimated. Binary reject:
    we never scale qty down — a scaled trade risks less than 1% and produces dwarf
    positions that are not worth the commission + slippage cost. Sizing uses day-start
    capital (equal risk weighting); this check uses live_capital as a hard floor to
    prevent broker rejections.
    """
    estimated_margin = raw_qty * signal.entry * settings.mis_margin_pct
    if estimated_margin <= live_capital:
        logger.debug(
            f"NSE equity margin check passed for {signal.symbol}: "
            f"est_margin={estimated_margin:,.0f} ({settings.mis_margin_pct:.0%} of {raw_qty}x{signal.entry:.2f}) "
            f"<= live_capital={live_capital:,.0f}"
        )
        return raw_qty
    logger.info(
        f"NSE equity margin floor: skipping {signal.symbol} - "
        f"est_margin={estimated_margin:,.0f} ({settings.mis_margin_pct:.0%} of "
        f"{raw_qty}x{signal.entry:.2f}) > live_capital={live_capital:,.0f}, "
        f"full qty {raw_qty} not feasible (rejected, not scaled down)"
    )
    return 0


async def _derivative_margin_qty(signal, raw_qty: int, live_capital: float) -> int:
    """Query SpanCalc for the exact margin and scale qty down if it does not fit."""
    actual_margin = await fetch_margin(
        symbol=signal.symbol,
        exchange=signal.exchange or settings.exchange,
        action="BUY" if signal.direction == Direction.LONG else "SELL",
        quantity=raw_qty,
        product=signal.product or resolved_product(settings, signal.strategy),
    )

    if actual_margin <= live_capital:
        logger.debug(
            f"Margin check passed for {signal.symbol}: "
            f"margin={actual_margin:,.0f} <= capital={live_capital:,.0f}"
        )
        return raw_qty

    # Scale proportionally — MIS margin is linear with qty
    adjusted_qty = math.floor(raw_qty * live_capital / actual_margin)
    logger.info(
        f"Qty adjusted for {signal.symbol}: {raw_qty} -> {adjusted_qty} "
        f"(margin={actual_margin:,.0f} > capital={live_capital:,.0f})"
    )
    return adjusted_qty


def _resolve_exit_qty(signal, pos: TrackedPosition) -> tuple[int, bool]:
    """Determine exit quantity and whether this is a full exit.

    Priority order for exit fraction:
    1. signal.exit_qty_pct — from PineScript ExitQtyPct field in alert (source of truth)
    2. strategy_profiles tp_levels config — fallback for strategies without ExitQtyPct
    3. 1.0 (full exit) — default

    Returns (exit_qty, is_full_exit).
    """
    # 0. multi_tp_enabled false (book-all): never a partial, whatever the signal carries
    # (or this position's side is not in multi_tp_sides: it books everything at TP1 as well)
    if not multi_tp_active(settings, signal.strategy, pos.direction):
        return pos.quantity, True

    # 1. PineScript-provided ExitQtyPct takes priority
    _raw = getattr(signal, "exit_qty_pct", None)
    exit_pct = _raw if isinstance(_raw, (int, float)) else None

    # 2. Fall back to tp_levels config if PineScript didn't provide ExitQtyPct
    if exit_pct is None:
        tp_level = getattr(signal, "tp_level", None)
        profile = settings.strategy_profiles.get(signal.strategy.upper(), {})
        tp_levels = profile.get("tp_levels", {})
        if tp_level and tp_levels:
            exit_pct = tp_levels.get(tp_level.upper(), 1.0)

    # 3. Default: full exit
    if exit_pct is None:
        exit_pct = 1.0

    if exit_pct >= 1.0:
        return pos.quantity, True

    exit_qty = math.floor(pos.quantity * exit_pct)
    if exit_qty <= 0:
        exit_qty = 1  # Always exit at least 1 share
    if exit_qty >= pos.quantity:
        return pos.quantity, True

    return exit_qty, False


def compute_next_tp(pos: TrackedPosition, tp_level: str | None) -> tuple[str, float] | None:
    """Compute the next TP price after a partial exit.

    Uses pos.tp (TP1 price) and pos.entry_price to derive R-multiples:
    - TP1 hit → next is TP1.5 at entry + 1.5R
    - TP1.5 hit → next is TP2 at entry + 2.0R
    - TP2 hit → next is TP3 at entry + 3.0R (only reachable with extended runner tiers, where
      TP2 becomes a partial exit instead of always closing the position — see breakout.pine's
      useExtendedRunnerTiers)
    - TP3 or unknown → None (no further standard TP level)

    Returns (next_label, next_price) or None if the next level cannot be computed.
    """
    if not tp_level or pos.tp <= 0 or pos.entry_price <= 0:
        return None
    r_distance = abs(pos.tp - pos.entry_price)
    if r_distance <= 0:
        return None
    next_levels: dict[str, tuple[str, float]] = {
        "TP1": ("TP1.5", 1.5),
        "TP1.5": ("TP2", 2.0),
        "TP2": ("TP3", 3.0),
    }
    next_info = next_levels.get(tp_level.upper())
    if next_info is None:
        return None
    next_label, multiplier = next_info
    if pos.direction == Direction.LONG:
        next_price = pos.entry_price + multiplier * r_distance
    else:
        next_price = pos.entry_price - multiplier * r_distance
    return (next_label, next_price)


async def _handle_exit(signal) -> None:
    """Handle an EXIT signal — close (or partially close) an existing position.

    Supports multi-TP partial exits via strategy_profiles config:
    - TP1 with exit_pct=0.5 -> exit 50% qty, keep position tracked with reduced qty
    - TP2 with exit_pct=1.0 -> exit remaining qty, unregister position
    - No tp_level (safety EXIT) -> exit full qty, unregister position

    EXIT pipeline: look up tracker -> resolve qty -> cancel SL (if full exit) ->
    MARKET SELL -> update tracker -> record PnL -> save
    """
    logger.info(f"EXIT signal | {signal.symbol} [{signal.strategy}]")

    # Serialize concurrent exit signals for the same position.
    # When multiple TP levels hit the same 5-min bar, TradingView fires all TP alerts
    # simultaneously at bar close. Telethon dispatches each as a separate asyncio task,
    # so without locking both handlers find the same position and place duplicate orders.
    # The lock ensures the second handler sees the already-closed/reduced position.
    async with _get_exit_lock(signal.symbol, signal.strategy):
        try:
            await _handle_exit_locked(signal)
        except BaseException:
            # exit_pending makes the tracker poll skip this position. A handler that dies while
            # holding it (an error, or a cancelled task) must not leave it owned, or a real
            # stop-hit close would never be booked and the risk slot never released.
            _release_exit_ownership(signal)
            raise


def _release_exit_ownership(signal) -> None:
    """Clear exit_pending on a position this handler failed to finish closing."""
    pos = tracker.find_position(signal.symbol, signal.strategy)
    if pos is not None:
        pos.exit_pending = False


async def _handle_exit_locked(signal) -> None:
    """Inner exit handler — must be called with the per-position exit lock held.

    Stages: abort guards -> position lookup/recovery -> SL-HIT reconcile ->
    resolve qty -> cancel SL -> send exit -> book P&L -> persist.
    """
    if _exit_blocked_by_time_exit(signal):
        return

    pos = tracker.find_position(signal.symbol, signal.strategy)
    if _exit_already_in_progress(signal, pos):
        return
    if pos is not None and getattr(pos, "time_exit_left_open", False) is True:
        logger.warning(
            f"EXIT skipped for {signal.symbol} [{signal.strategy}]: the time exit could not "
            "close it and the broker still holds it; close it by hand"
        )
        return
    if await _late_exit_refused(signal, pos):
        return
    if pos is not None:
        pos.exit_pending = True

    if pos is None:
        pos = await _recover_position_from_broker(signal)
        if pos is None:
            return

    if await _abort_exit_on_rejected_entry(signal, pos):
        return

    tp_level = getattr(signal, "tp_level", None)
    if tp_level == "SL":
        await _reconcile_sl_hit(signal, pos)
        return

    exit_qty, is_full_exit = _resolve_exit_qty(signal, pos)
    logger.info(
        f"EXIT: {pos.symbol} tp_level={tp_level} exit_qty={exit_qty}/{pos.quantity} "
        f"full_exit={is_full_exit}"
    )

    # The sender accepts only NSE+MIS and NSE+CNC. Decide that BEFORE the stop is cancelled: a
    # cancelled stop followed by a refused exit would leave the position unprotected.
    refusal = route_refusal(pos.exchange, pos.product)
    if refusal is not None:
        logger.critical(
            f"EXIT not attempted for {pos.symbol} [{pos.strategy}] exchange={pos.exchange!r} "
            f"product={pos.product!r}: {refusal}; its stop (if any) was left untouched and the position "
            "is still tracked; close it by hand"
        )
        pos.claimed_exit = ""
        pos.exit_pending = False
        return

    sl_cancelled = await _cancel_sl_before_exit(pos)
    if pos.stop_filled_in_cancel is True:
        # A stop executed before or while it was being cancelled: the position may be flat or
        # smaller, and a tracked-size exit would then open a short. Trust the broker's quantity.
        pos.stop_filled_in_cancel = False
        own = await tracker.fetch_own_position(
            pos.symbol, pos.strategy, pos.exchange or settings.exchange, pos.product
        )
        if own == 0:
            logger.warning(f"EXIT: {pos.symbol} stop executed during cancel, broker flat; reconciling, no order sent")
            await _reconcile_sl_hit(signal, pos, broker_flat_confirmed=True)
            return
        if own is not None and abs(own) < pos.quantity:
            logger.warning(
                f"EXIT: {pos.symbol} stop partly executed, broker holds {abs(own)} of {pos.quantity}; "
                "exiting only the shares still held"
            )
            pos.quantity = abs(own)
            exit_qty, is_full_exit = _resolve_exit_qty(signal, pos)
    if tp_level == trade_policy.MISSED_STOP_SAFETY and not sl_cancelled:
        await _resolve_failed_missed_stop_cancel(signal, pos)
        return

    # A full exit that times out may still fill; the poll then books the close under this label
    # instead of assuming the stop. Cleared unless the exit is held as unconfirmed.
    pos.claimed_exit = (tp_level or "EXIT") if is_full_exit else ""
    exit_sent_at = datetime.now(IST).replace(microsecond=0)  # broker stamps are whole seconds
    exit_order, trade_result = await _place_exit_order(pos, exit_qty)
    if trade_result.settled:
        pos.exit_pending = False  # the poll books the close from the fill already recorded
        return
    if trade_result.status != OrderStatus.TIMEOUT:
        pos.claimed_exit = ""

    if trade_result.status == OrderStatus.SUCCESS:
        if not await _book_exit_result(
            signal, pos, tp_level, exit_qty, is_full_exit, trade_result,
            sl_cancelled=bool(sl_cancelled), exit_order=exit_order, sent_at=exit_sent_at,
        ):
            return
        if is_full_exit:
            await _sweep_protective_orders(pos)  # a late-landing stop on a flat position opens a short
            # book_close() (via _finalize_full_exit -> tracker.book_close ->
            # db.save_tracker_exit) already wrote the authoritative EXIT row for this close,
            # with the real computed total_pnl/exit_types in its context. save() below writes
            # the RAW signal's own context, which is empty for a plain TP-HIT/EXIT alert - a
            # second EXIT row for the same close, at 0 recorded P&L. fetch_day_trades() reads
            # every EXIT row, so this silently double-counted the close as its own "trade"
            # (a phantom win, since 0 >= 0) everywhere trades.db is read: the ledger, the EOD
            # report and the day summary. Partial exits still need this call - it
            # is the only row ever written for that leg (see db.fetch_day_trades()).
            return
    else:
        await _handle_exit_order_failure(pos, trade_result, stop_cancelled=bool(sl_cancelled))

    save(signal, exit_order, trade_result)


def _exit_blocked_by_time_exit(signal) -> bool:
    """True if time_exit_all() owns the close and this exit must stand down.

    time_exit cancels all orders then closes each leg at market — a concurrent TP signal
    would try to cancel the same SL (already gone) and place a duplicate exit order.
    """
    if not tracker._time_exit_active:
        return False
    # Only a confirmed NSE+MIS leg is part of the square-off pass. A CNC leg (or an unknown one,
    # refused later before any cancel) is not closed by it, so its exit is not dropped here.
    pos = tracker.find_position(signal.symbol, signal.strategy)
    if pos is not None:
        exchange, product = getattr(pos, "exchange", ""), getattr(pos, "product", "")
    else:
        exchange = signal.exchange or settings.exchange
        product = signal.product or resolved_product(settings, signal.strategy)
    if not is_mis_eod_leg(exchange, product):
        return False
    logger.info(
        f"EXIT skipped for {signal.symbol}: time_exit_all() in progress, positions closing via time exit"
    )
    return True


async def _entry_stale_before_send(signal) -> bool:
    """True if this entry has aged past the freshness limit while it waited to be sent."""
    origin = freshness.current_origin()
    if origin is None:
        return False
    age = freshness.stale_age(origin, settings.stale_signal_seconds)
    if age is None:
        return False
    reason = f"stale by {age:.0f}s at send time (limit {settings.stale_signal_seconds}s)"
    logger.warning(f"Refusing stale entry {signal.strategy} {signal.symbol}: {reason}")
    await _decline(signal, stage="stale", reason=reason)
    return True


async def _late_exit_refused(signal, pos) -> bool:
    """True if a late EXIT alert must not act on the position it finds.

    An alert older than the freshness limit (a backlog after a Telegram outage) is processed,
    but only against a position it can belong to: one that was already open when the alert was
    sent. An alert sent before this position was entered belongs to an earlier position of the
    same name, and with nothing tracked there is nothing to validate it against. Fresh alerts
    are never judged here.
    """
    origin = freshness.current_origin()
    if origin is None or freshness.stale_age(origin, settings.stale_signal_seconds) is None:
        return False
    if pos is None:
        reason = "late EXIT alert and no tracked position to check it against"
    elif origin < pos.entry_time:
        reason = (
            f"late EXIT alert was sent {origin.astimezone(IST):%H:%M:%S} IST, before this "
            f"position was entered ({pos.entry_time:%H:%M:%S}); it belongs to an earlier position"
        )
    else:
        return False
    logger.warning(f"EXIT refused for {signal.symbol} [{signal.strategy}]: {reason}")
    await _decline(signal, stage="late_exit", reason=reason)
    return True


def _exit_already_in_progress(signal, pos) -> bool:
    """True if another handler is mid-exit on this position.

    asyncio.Lock serializes tasks, but Telethon can dispatch multiple simultaneous TP
    alerts as separate tasks before any acquires the lock. The flag is set/cleared
    synchronously (no await between check and set), so it is safe in single-threaded
    asyncio — it catches the rare case where the lock re-enters before the previous
    handler fully clears the position.
    """
    if pos is not None and getattr(pos, "exit_pending", False) is True:
        logger.warning(
            f"EXIT: {signal.symbol} exit already in progress (duplicate TP signal), skipping"
        )
        return True
    return False


async def _recover_position_from_broker(signal) -> "TrackedPosition | None":
    """Rebuild a TrackedPosition after an engine restart lost tracker state.

    Queries the broker for the live quantity and the trades.db audit trail for the
    entry context. Returns None (after logging) when there is nothing to exit.
    """
    logger.warning(
        f"EXIT: {signal.symbol} not in tracker for strategy={signal.strategy}, "
        "checking broker API (engine restart fallback)"
    )
    exchange = signal.exchange or settings.exchange
    if not _executor.UNRESOLVED_REGISTRY_READY:
        # No startup run has validated a positionbook yet, so the registry below cannot be
        # trusted to be complete: refuse before any read.
        _refuse_untracked_exit(signal, exchange, "positionbook not reconciled at startup", {})
        return None
    if unresolved_identity_key(signal.symbol, exchange) in UNRESOLVED_BROKER_IDENTITIES:
        # Startup found a broker row on this symbol it could not attribute or track. Rebuilding
        # from a broker read would size the exit from rows that may include another strategy's
        # shares: refuse, send nothing.
        logger.critical(
            f"EXIT: {signal.symbol} exchange={exchange} strategy={signal.strategy} not recovered: "
            "unresolved broker position (startup could not attribute or track it); no read, "
            "no order sent, close it by hand"
        )
        return None
    # The profile product is the source of truth. A product that is missing or that conflicts
    # with it is unknown: no broker row may be guessed and no position rebuilt.
    product = resolved_product(settings, signal.strategy)
    refusal = route_refusal(exchange, product)
    if refusal is not None or (signal.product and signal.product != product):
        logger.critical(
            f"EXIT: {signal.symbol} [{signal.strategy}] not recovered, product unknown (not "
            f"confirmed MIS): configured={product!r} signal={signal.product!r} "
            f"exchange={exchange!r}; no order sent, close it by hand if the broker holds it"
        )
        return None
    if tracker.other_strategy_exit_in_flight(signal.symbol, exchange, product, signal.strategy):
        # The attribution below is only valid when no other strategy's fill is half-booked.
        logger.warning(
            f"EXIT: {signal.symbol} for {signal.strategy} not recovered: another strategy is "
            "mid-exit on the same broker position, so its share cannot be derived yet; no order sent"
        )
        return None
    # The broker nets by symbol across strategies, so the net quantity alone proves nothing
    # about who owns it (a Pine TP alert must not sell shares that belong to BREAKOUT-PY, TCS,
    # 2026-10-01). Rebuild only on evidence of this strategy's ownership AND product.
    entry, row_qty, refusal_reason, evidence = await _untracked_exit_evidence(
        signal, exchange, product
    )
    if entry is None:
        if refusal_reason is None:  # a flat row of the right product: nothing to exit
            logger.warning(f"EXIT: no open position for {signal.symbol} (strategy={signal.strategy})")
        else:
            _refuse_untracked_exit(signal, exchange, refusal_reason, evidence)
        return None

    # Negative qty from broker means SHORT position; positive means LONG. The quantity is the
    # entry's own, never more than the broker net.
    fallback_direction = Direction.SHORT if row_qty < 0 else Direction.LONG

    return TrackedPosition(
        symbol=signal.symbol,
        strategy=signal.strategy,
        exchange=exchange,
        product=product,
        entry_price=entry["entry"],
        quantity=min(entry["quantity"], abs(row_qty)),
        sl=entry["sl"],
        tp=entry["tp"],
        direction=fallback_direction,
        entry_order_id=entry["order_id"],
        sl_order_id="",
    )


def _refuse_untracked_exit(signal, exchange, reason: str, evidence: dict) -> None:
    """The ONE CRITICAL for an untracked exit that is refused: nothing is read further, sent or
    cancelled by the caller after this."""
    logger.critical(
        f"EXIT: {signal.symbol} exchange={exchange} strategy={signal.strategy} not recovered: "
        f"{reason}; evidence={evidence}; no order sent, nothing cancelled, close it by hand"
    )


def _entry_date_ist(executed_at):
    """The IST calendar date of a trades.db executed_at stamp, or None when unreadable.

    The stamp is a naive IST isoformat string; a tz-aware one is converted to IST.
    """
    try:
        stamp = datetime.fromisoformat(str(executed_at))
    except (TypeError, ValueError):
        return None
    return (stamp.astimezone(IST) if stamp.tzinfo else stamp).date()


async def _untracked_exit_evidence(signal, exchange: str, product: str):
    """Check that the broker net quantity on (symbol, exchange, product) is this strategy's.

    Returns (entry, broker_row_qty, "", {}) when every check holds, (None, 0, None, evidence) when
    the broker row is flat, else (None, 0, reason, evidence) naming the check that failed.
    Checks: (b) the positionbook has exactly one row for symbol/exchange whose raw product
    equals the resolved product; (c) trades.db has an open entry of exactly this strategy on the
    symbol, on the row's side, and for MIS dated today in IST (CNC: any day, see the limitation
    note at the check); (d) no other strategy has an open entry (trades.db, or tracked)
    on the symbol and exchange. Any read that fails or returns nothing usable is a refusal.
    Reuses fetch_positionbook, fetch_last_entry_trade(any_day=True) (the restore lookup),
    fetch_all_open_positions and tracker.tracked_positions.
    """
    symbol_key = signal.symbol.upper()
    strategy_key = signal.strategy.upper()
    evidence: dict = {"product": product}
    try:
        book = await fetch_positionbook()
    except Exception as exc:  # noqa: BLE001 - any failure is "unreadable", never a flat book
        return None, 0, "positionbook unreadable", {**evidence, "error": type(exc).__name__}
    if not isinstance(book, list):
        return None, 0, "positionbook unreadable", evidence
    rows = [
        p for p in book
        if isinstance(p, dict) and str(p.get("symbol", "")).upper() == symbol_key
        and (not p.get("exchange") or str(p.get("exchange")).upper() == str(exchange).upper())
        and p.get("product") == product
    ]
    evidence["broker_rows"] = [(p.get("product"), p.get("quantity")) for p in rows]
    if len(rows) != 1:
        which = "no broker row" if not rows else "ambiguous broker rows"
        return None, 0, f"{which} for the symbol with product {product!r} (row product must equal it)", evidence
    try:
        row_qty = int(rows[0].get("quantity", 0))
    except (TypeError, ValueError):
        return None, 0, "broker row quantity unreadable", evidence
    if row_qty == 0:
        return None, 0, None, evidence
    try:
        entry = fetch_last_entry_trade(signal.symbol, signal.strategy, any_day=True)
        open_entries = fetch_all_open_positions()
        others = {
            str(o.get("strategy", "")) for o in open_entries
            if str(o.get("symbol", "")).upper() == symbol_key
            and str(o.get("strategy", "")).upper() != strategy_key
        }
        for name in (getattr(settings, "strategy_profiles", None) or {}):
            if str(name).upper() != strategy_key and fetch_last_entry_trade(
                signal.symbol, name, any_day=True
            ) is not None:
                others.add(str(name))
        others |= {
            p.strategy for p in tracker.tracked_positions()
            if p.symbol.upper() == symbol_key and p.strategy.upper() != strategy_key
            and str(p.exchange or "").upper() == str(exchange).upper()
        }
    except Exception as exc:  # noqa: BLE001 - unreadable trades.db / tracker is no evidence
        return None, 0, "trades.db or tracker unreadable", {**evidence, "error": type(exc).__name__}
    evidence["own_entry"] = None if entry is None else (entry["direction"].name, entry["quantity"])
    evidence["other_strategies_on_symbol"] = sorted(others)
    if entry is None or entry["quantity"] <= 0:
        return None, 0, "no open entry trade in trades.db for this strategy on the symbol", evidence
    if (entry["direction"] == Direction.LONG) != (row_qty > 0):
        return None, 0, "entry direction does not match the broker row side", evidence
    if product == "MIS":
        # A MIS position cannot outlive its trading day (the broker squares it off), so an open
        # entry from an earlier day cannot own today's MIS net. executed_at is a NAIVE IST
        # isoformat string (db.py), so its calendar date is compared with today's IST date; a
        # tz-aware stamp is converted to IST first. any_day=True is kept because it also
        # carries the "no later closing EXIT" check, which a today-only lookup would lose.
        entry_day = _entry_date_ist(entry.get("executed_at"))
        evidence["entry_date"] = str(entry_day) if entry_day else str(entry.get("executed_at"))
        if entry_day != datetime.now(IST).date():
            return (
                None, 0,
                "MIS entry is not from today; ownership not established "
                f"(entry dated {entry_day or 'unreadable'})",
                evidence,
            )
    # KNOWN LIMITATION (CNC, not changed): a CNC entry may be from an earlier day, and nothing
    # here can show it is still the live position (it may have been closed or re-bought by
    # hand, and reliable broker trade history is not available). Recovery trusts the strategy's
    # latest open entry in trades.db, with checks (b) and (d) above and below.
    if others:
        return (
            None, 0,
            f"another strategy ({', '.join(sorted(others))}) has an open entry or position on the "
            "same symbol and exchange, so ownership of the broker net cannot be established",
            evidence,
        )
    return entry, row_qty, "", {}


def _recover_entry_context(signal) -> tuple[float, float, float, str]:
    """Recover (entry, sl, tp, order_id) for an exit signal from the audit trail.

    EXIT signals synthesize entry=sl=tp=0, so without this lookup the partial-exit
    SL re-placement logic computes new_sl=0 and skips the bracket, leaving the
    remaining qty un-protected. (RBLBANK incident, 2026-05-04: 18 qty unprotected
    after engine restart + TP1.) Falls back to the signal's own values.
    """
    recovered = fetch_last_entry_trade(signal.symbol, signal.strategy)
    if recovered is None:
        logger.warning(
            f"EXIT recovery [{signal.symbol}]: no entry trade found in trades.db today "
            "— partial-exit SL re-placement may be skipped"
        )
        return signal.entry, signal.sl, signal.tp, ""

    logger.info(
        f"EXIT recovery [{signal.symbol}]: restored from trades.db "
        f"entry={recovered['entry']} sl={recovered['sl']} tp={recovered['tp']} "
        f"order_id={recovered['order_id']}"
    )
    return recovered["entry"], recovered["sl"], recovered["tp"], recovered["order_id"]


async def _abort_exit_on_rejected_entry(signal, pos) -> bool:
    """Guard against phantom exits. True if the exit must be abandoned.

    If the entry order was never confirmed as filled, verify the broker status before
    placing an exit. A rejected entry leaves no real position; placing a SELL without
    one would create an unintended naked short.
    """
    if not (pos.entry_order_id and pos.fill_price == 0.0):
        return False

    order_status = await fetch_order_status(pos.entry_order_id, pos.strategy)
    status_lower = order_status.lower()
    if status_lower not in ("rejected", "cancelled", "cancel"):
        return False

    # BUG-084: a cancelled / rejected order can carry a partial fill. Read the filled quantity
    # BEFORE calling the entry unfilled. Positive or unreadable = real / unknown exposure: the
    # exit is abandoned WITHOUT cancelling the stop, releasing the slot or unregistering, and
    # nothing is sent (ownership of the exposure is unknown, so nothing is closed either).
    filled = await tracker._entry_filled_quantity(pos)
    # Round 3: a zero fill contradicted by "the position was seen open" is not proof of no fill.
    contradicted = filled == 0 and pos.ever_seen_nonzero_qty
    # Round 4: an exact zero is also contradicted by a CONFIRMED FILLED stop (check (a), one extra
    # read, only here). The tracker helper emits its own rate-limited CRITICAL and keeps the registry.
    if filled == 0 and not contradicted and await tracker._refuse_contradicted_zero(
        tracker._key(pos.symbol, pos.strategy), pos, order_status=status_lower
    ):
        pos.exit_pending = False  # the entry stays managed, nothing is exiting
        return True
    if filled != 0 or contradicted:
        flag_entry_exposure(pos.symbol, getattr(pos, "exchange", "") or settings.exchange)
        pos.exit_pending = False  # the caller set it; the entry stays managed, nothing is exiting
        key = _exit_lock_key(pos.symbol, pos.strategy) + "|abort_exit_fill"
        now = time.monotonic()
        last = _sl_hit_unproven_alerted.get(key)
        if last is None or now - last >= _SL_HIT_UNPROVEN_ALERT_INTERVAL_S:
            _sl_hit_unproven_alerted[key] = now
            logger.critical(
                f"EXIT: {pos.symbol} [{pos.strategy}] entry order {pos.entry_order_id} is {status_lower} but its "
                f"filled quantity is {describe_entry_fill(filled)}"
                f"{' but the position was previously observed with a nonzero quantity (contradictory); operator reconciliation is required' if contradicted else ''}: exit abandoned, the entry stays "
                "tracked with its stop, nothing released, cancelled or resent; the (exchange, symbol) stays in the "
                f"unresolved registry. Check the broker position by hand; {describe_kept_stop(pos.sl_order_id)}"
            )
        return True

    logger.warning(
        f"EXIT: {pos.symbol} entry order {pos.entry_order_id} was {status_lower} "
        "— aborting exit (no real position). Cancelling orphaned SL and releasing slot."
    )
    if pos.sl_order_id:
        await cancel_order(pos.sl_order_id, pos.strategy)
        logger.info(f"EXIT: cancelled orphaned SL {pos.sl_order_id} for {pos.symbol}")
    risk_engine.record_rejection(strategy=pos.strategy, symbol=pos.symbol)
    tracker.unregister(signal.symbol, signal.strategy)
    return True


async def _sl_hit_is_proven(pos) -> bool:
    """True when the broker confirms the position is closed: the tracked stop is `complete`, or
    the position book has a ROW for it at 0. openposition's 0 is never proof: it answers 0 for a
    missing row and for a failed read. A stop the broker reports as still working did not fire,
    so that is refused without reading the position. An unreadable stop or book is not proof."""
    if pos.sl_order_id:
        status = (await fetch_order_status(pos.sl_order_id, pos.strategy)).lower()
        if status in ("complete", "filled"):
            return True
        if status and status not in ("cancelled", "cancel", "rejected"):
            return False
    if not pos.product:
        log_unknown_product_once(pos, "stop-hit proof")
        return False  # an unknown product is never proof of a closed position
    own = await tracker.fetch_own_position_proven(
        pos.symbol, pos.strategy, pos.exchange or settings.exchange, pos.product
    )
    return own == 0


async def _alert_sl_hit_unproven(pos) -> None:
    """Log the unproven stop-loss hit, at most once per position per 10 minutes."""
    key = _exit_lock_key(pos.symbol, pos.strategy)
    now = time.monotonic()
    last = _sl_hit_unproven_alerted.get(key)
    if last is not None and now - last < _SL_HIT_UNPROVEN_ALERT_INTERVAL_S:
        return
    _sl_hit_unproven_alerted[key] = now
    logger.warning(
        f"SL HIT UNPROVEN: {pos.symbol} [{pos.strategy}]: the chart reported a stop-loss hit, but "
        "the broker still shows the position open. Nothing was cancelled or closed. The position "
        "keeps its stop-loss order."
    )


async def _reconcile_sl_hit(signal, pos, *, broker_flat_confirmed: bool = False) -> None:
    """Book a close the broker SL-M already executed.

    Do NOT place another SELL (would create naked short). Just clean up tracker.

    A chart "SL HIT" alert is not proof. Unless the caller has just read the broker flat
    (`broker_flat_confirmed`), the close is booked only when the tracked stop is `complete` or the
    broker's position reads 0. Otherwise the position, its stop and its registration are left
    untouched: cancelling the stop of a position the broker still holds leaves it unprotected.
    """
    if not broker_flat_confirmed and not await _sl_hit_is_proven(pos):
        logger.warning(
            f"EXIT: SL HIT alert for {pos.symbol} [{pos.strategy}] is not confirmed by the broker "
            f"(stop {pos.sl_order_id or '(none)'} not complete, position not read as flat); "
            "keeping the position and its stop, nothing cancelled or booked"
        )
        pos.exit_pending = False
        await _alert_sl_hit_unproven(pos)
        return
    logger.info(
        f"EXIT: SL HIT reconcile for {pos.symbol} — no broker order placed, cleaning up tracker"
    )
    sl_fill = None
    if pos.sl_order_id:
        sl_fill = await fetch_order_fill_price(pos.sl_order_id, pos.strategy, max_attempts=1)
        await cancel_order(pos.sl_order_id, pos.strategy)
    pnl_delta, current_realised = await _book_realised_pnl_delta()
    base_price = pos.fill_price or pos.entry_price
    if sl_fill and base_price:
        # The stop's own fill, not the portfolio delta (which absorbs other strategies' closes).
        pnl_delta = leg_pnl(pos.direction, base_price, sl_fill, pos.quantity)
    await tracker.book_close(
        pos,
        pnl_delta=pnl_delta,
        exit_price=sl_fill or pos.sl,
        exit_types=["SL"],
        hold_minutes=_hold_minutes(pos),
        max_trades=settings.max_trades_per_day,
        new_realised_pnl=current_realised,
    )
    tracker.unregister(signal.symbol, signal.strategy)
    risk_engine.record_close(pnl=pnl_delta, strategy=pos.strategy, symbol=pos.symbol)
    await tracker.maybe_send_day_summary()


async def _cancel_sl_before_exit(pos) -> bool:
    """ALWAYS cancel SL before placing an exit order. True when no stop is left working.

    Indian brokers treat any SELL while SL SELL is active as a new SHORT position
    (FUND LIMIT INSUFFICIENT). SL must be cancelled first, even for partial exits.

    The tracked id is not trusted to be the only stop: a timed-out stop request can land late
    and leave an untracked twin (HINDALCO 2026-10-14, the twin fired on a flat position and
    opened a 319 short). Every live protective order of this strategy on the symbol is
    cancelled and the order book is re-read to verify. An unreadable book cannot prove the
    stops are gone, but the exit still has to go out: it is logged and the post-exit sweep
    tries again.
    """
    tracked_ok = True
    if pos.sl_order_id:
        tracked_ok = bool(await cancel_order(pos.sl_order_id, pos.strategy))
        if tracked_ok:
            logger.info(f"EXIT: SL order {pos.sl_order_id} cancelled for {pos.symbol}")
        else:
            logger.warning(f"EXIT: failed to cancel SL {pos.sl_order_id} for {pos.symbol}")
            # A stop that already executed cannot be cancelled, and the sweep below finds no
            # live stop either - so it reports clear. Flag the fill so the caller reads the
            # broker quantity before it sells into a flat position.
            # An unreadable status counts too: the stop may have sold, and only the broker's
            # quantity can show whether an exit would sell shares that are no longer held.
            status = (await fetch_order_status(pos.sl_order_id, pos.strategy)).lower()
            if status in ("complete", "partially filled", ""):
                pos.stop_filled_in_cancel = True
                logger.warning(
                    f"EXIT: tracked SL {pos.sl_order_id} for {pos.symbol} "
                    f"{('already ' + status) if status else 'status unreadable'}; "
                    "checking the broker position before any exit"
                )
    sweep = await _sweep_protective_orders(pos)
    if not sweep.readable:
        return tracked_ok
    return tracked_ok and sweep.clear


async def _sweep_protective_orders(pos):
    """Cancel every live protective order of pos.strategy on pos.symbol; log what it found."""
    action = "SELL" if pos.direction == Direction.LONG else "BUY"
    sweep = await cancel_live_protective_orders(
        pos.symbol, pos.strategy, action, fetch_book=fetch_orderbook, cancel=cancel_order
    )
    if sweep.confirmed_cancelled:
        logger.warning(
            f"EXIT: live stop order(s) {list(sweep.confirmed_cancelled)} for {pos.symbol} "
            f"[{pos.strategy}] confirmed cancelled by the order book (tracked id {pos.sl_order_id or 'none'})"
        )
    if sweep.executed:
        pos.stop_filled_in_cancel = True
        logger.warning(
            f"EXIT: stop order(s) {list(sweep.executed)} for {pos.symbol} filled while being "
            "cancelled; the broker position may differ from the tracked quantity"
        )
    if not sweep.readable:
        logger.error(
            f"EXIT: order book unreadable, cannot verify {pos.symbol} [{pos.strategy}] has no "
            "live stop left"
        )
    elif not sweep.clear:
        logger.error(
            f"EXIT: a live stop for {pos.symbol} [{pos.strategy}] is not proved cancelled: "
            f"unresolved={list(sweep.unresolved)} (cancel requested for {list(sweep.cancelled)})"
        )
    return sweep


async def _resolve_failed_missed_stop_cancel(signal, pos) -> None:
    """For a missed-stop safety exit whose SL cancel failed: never send a second close.

    The cancel can fail because the stop has just filled. Broker flat: book it as the stop hit.
    Otherwise (still held, or unknown) abort this exit; the runner retries on the next bar.
    Only the MISSED_STOP_SAFETY label takes this path, so every other exit is unchanged.
    """
    if not pos.product:
        log_unknown_product_once(pos, "missed-stop close")
        pos.exit_pending = False
        return  # unknown product: not proof of a flat position, and no second close
    own = await tracker.fetch_own_position(
        pos.symbol, pos.strategy, pos.exchange or settings.exchange, pos.product
    )
    if own == 0:
        logger.warning(f"EXIT: {pos.symbol} stop already executed at the broker; reconciling, no order sent")
        await _reconcile_sl_hit(signal, pos, broker_flat_confirmed=True)
        return
    logger.warning(
        f"EXIT: {pos.symbol} missed-stop close aborted: SL cancel failed and broker position is "
        f"{own}; not sending a second close while the stop may be live (runner retries next bar)"
    )
    pos.exit_pending = False


async def _place_exit_order(pos, exit_qty: int):
    """Build and send the MARKET exit order. Returns (order, result)."""
    exit_order = build_exit_order(
        symbol=pos.symbol,
        exchange=pos.exchange,
        quantity=exit_qty,
        product=pos.product,
        strategy_tag=pos.strategy,
        direction=pos.direction,
    )
    return exit_order, await _send_exit_with_retries(exit_order, pos)


#: Start of the core's rejection of an identical order still being placed
#: (sandbox/order_manager.py INFLIGHT_REJECTION_PREFIX), compared case-insensitively.
_INFLIGHT_REJECTION_MARKER = "duplicate order in flight"


def _is_inflight_rejection(result: TradeResult) -> bool:
    """Did the core refuse this send because an identical copy is still being placed?"""
    return (
        result.status == OrderStatus.REJECTED
        and (
            result.inflight
            # Fallback for a result built without the flag: match the core's message text.
            or _INFLIGHT_REJECTION_MARKER in (result.message or "").lower()
        )
    )


async def _send_exit_with_retries(exit_order, pos) -> TradeResult:
    """Send the MARKET exit order, retrying up to bracket_tp_exit_retries.

    MARKET orders rarely reject but network timeouts are possible. We retry on any
    non-SUCCESS status. After SL cancel the position is unprotected, so we must exit.

    A client-side TIMEOUT is never retried blindly: see order_reconcile for why. The order
    is resent only when the broker's order book was read and holds no copy of it. When that
    cannot be established, nothing more is sent for this position until a later attempt
    reconciles it (the held result is a TIMEOUT, so the caller leaves the position
    registered and the next exit signal or bar tries again).
    """
    time_left = _exit_time_left.get()
    if time_left is None:
        held = await _settle_prior_uncertain_exit(exit_order, pos)
        if held is not None:
            return held
    else:
        # The time exit: an unsettled earlier exit is held WITHOUT the settle read. That read can
        # take about a minute, and the order it would clear for may go out after the deadline,
        # beside the 14:55 square-off. The sweeper settles it later.
        pending = order_reconcile.get_uncertain(pos.strategy, pos.symbol)
        if pending is not None and pending.kind == "EXIT":
            logger.critical(
                f"EXIT {pos.symbol} [{pos.strategy}]: an earlier exit is still unconfirmed; the "
                "time exit sends nothing beside it and does not read the book for it"
            )
            return TradeResult(
                status=OrderStatus.TIMEOUT,
                message=f"UNCERTAIN: an earlier exit for {pos.symbol} [{pos.strategy}] is unconfirmed; not resent",
            )
    trade_result = TradeResult(status=OrderStatus.ERROR, message="Not attempted")
    attempt_started = datetime.now(IST).replace(microsecond=0)  # broker stamps are whole seconds
    resent_after_absent = False  # a timed-out copy was proven absent and the exit went out again
    # The EOD pass sends ONE attempt per leg (no replacement orders): _exit_single_attempt.
    _max_attempts = 1 if _exit_single_attempt.get() else settings.bracket_tp_exit_retries
    for _attempt in range(1, _max_attempts + 1):
        if time_left is not None and time_left() < settings.order_timeout:
            # A send's worst case is order_timeout: it must end before the deadline.
            logger.warning(
                f"EXIT for {exit_order.symbol}: no new attempt, the time exit's deadline is too near"
            )
            if _attempt == 1:
                trade_result = TradeResult(status=OrderStatus.ERROR, message=DEADLINE_NOT_SENT)
            break
        trade_result = await send_order(exit_order)
        if trade_result.status == OrderStatus.SUCCESS:
            if resent_after_absent:
                _watch_for_late_duplicate(exit_order, pos, attempt_started, trade_result.order_id)
            break
        logger.warning(
            f"EXIT attempt {_attempt}/{_max_attempts} failed for "
            f"{pos.symbol}: {trade_result.message}"
        )
        # BUG-019: a core "identical order in flight" rejection means a copy of this exit is
        # still being placed. It is reconciled like a timeout and never answered with a resend.
        in_flight = _is_inflight_rejection(trade_result)
        if (trade_result.status == OrderStatus.TIMEOUT or in_flight) and time_left is not None:
            # The time exit has no time for the book reads and the late-fill watch of a
            # reconcile (about 60 s + 120 s), and nothing may be sent again: mark the exit
            # unconfirmed and hand it back. The leg stays tracked; the sweeper and the poll
            # settle it, and a late fill is labelled TIME.
            order_reconcile.mark_uncertain(
                order_reconcile.UncertainOrder(
                    strategy=pos.strategy, symbol=pos.symbol, action=exit_order.action.value,
                    quantity=exit_order.quantity, since=attempt_started, kind="EXIT",
                    watch_until=datetime.now(IST) + timedelta(seconds=_LATE_FILL_WATCH_SECONDS),
                )
            )
            return await _hold_uncertain_exit(
                exit_order, pos, "the time exit's deadline leaves no time to check the order book",
                notify=False,
            )
        if trade_result.status == OrderStatus.TIMEOUT or in_flight:
            # The window restarts at EVERY send. Counted from the first send it was spent by the
            # time attempt 2 timed out (2026-11-04 AXISBANK: attempt 3 left 0.5 s later).
            window_start = datetime.now(IST)
            outcome = await _reconcile_exit(
                exit_order, pos, attempt_started, window_start=window_start,
                attempt=_attempt, hold_if_clean=in_flight and _attempt >= _max_attempts,
            )
            if outcome.status == OrderStatus.SUCCESS:
                logger.info(
                    f"EXIT for {pos.symbol} confirmed live on the broker despite client "
                    f"timeout: id={outcome.order_id} (attempt {_attempt})"
                )
                if resent_after_absent:
                    _watch_for_late_duplicate(exit_order, pos, attempt_started, outcome.order_id)
                return outcome
            if outcome.status == OrderStatus.TIMEOUT:
                return outcome
            resent_after_absent = True  # the book stayed clean for the whole watch: resend
        if _attempt < _max_attempts:
            delay = settings.bracket_retry_delay
            if time_left is not None:
                delay = min(delay, max(0.0, time_left()))
            await asyncio.sleep(delay)
    return trade_result


def _watch_for_late_duplicate(exit_order, pos, since: datetime, order_id: str) -> None:
    """After a resend, keep watching for the timed-out original: it can still land.

    The 120 s late-fill watch does not bound the server: a sandbox MARKET order makes up to three
    quote attempts on a client with a 120 s timeout, so a copy can complete minutes after it was
    sent. If it does, the sweeper treats it as a duplicate of this exit (see _sweep_late_duplicates).
    """
    order_reconcile.watch_late_duplicate(
        order_reconcile.LateDuplicateWatch(
            strategy=pos.strategy, symbol=pos.symbol, exchange=pos.exchange, product=pos.product,
            action=exit_order.action.value, quantity=exit_order.quantity, since=since,
            until=datetime.now(IST) + timedelta(seconds=_LATE_DUPLICATE_WATCH_SECONDS),
            known_ids=frozenset({order_id}) if order_id else frozenset(),
            direction=pos.direction, pre_exit_quantity=pos.quantity,
        )
    )
    logger.warning(
        f"EXIT {exit_order.action.value} {exit_order.quantity} {pos.symbol} [{pos.strategy}] was resent "
        f"(id={order_id}) after a timeout: watching {_LATE_DUPLICATE_WATCH_SECONDS:.0f}s for the original"
    )


def _booked_ids_today(symbol: str) -> frozenset[str]:
    """Order ids this engine already booked today on `symbol`, for a reconcile to skip.

    A same-side, same-size order is not proof of THIS order: an earlier booked fill adopted as a
    timed-out exit books a close that was never sent. The strategy tag cannot tell them apart in
    live (a broker's book carries no tag). A stop that filled is NOT excluded: if it closed the
    position, the reconcile must see it.
    """
    return frozenset(fetch_order_ids_today(symbol))


async def _reconcile_exit(
    exit_order, pos, since: datetime, *, window_start: datetime | None = None,
    attempt: int = 1, hold_if_clean: bool = False,
) -> TradeResult:
    """Settle a timed-out exit against the order book.

    `since` is the FIRST send of this exit: every copy placed since then counts. `window_start`
    is when this attempt's own late-fill window opens (default: `since`). `hold_if_clean` holds
    the exit instead of reporting "no copy" when the window ends clean, for the last attempt
    after the core reported a copy in flight that the book never showed.

    SUCCESS: the broker holds it, adopt the id. TIMEOUT: uncertain, the position is marked and
    a CRITICAL alert raised, do not resend. ERROR: the book was read and has no copy, a resend is
    safe.
    """
    result = await order_reconcile.reconcile_timed_out_order(
        symbol=exit_order.symbol,
        action=exit_order.action.value,
        quantity=exit_order.quantity,
        since=since,
        fetch_orderbook=fetch_orderbook,
        attempts=settings.entry_timeout_recovery_attempts,
        delay=settings.entry_timeout_recovery_delay_seconds,
        strategy=pos.strategy,
        exclude=_booked_ids_today(exit_order.symbol),
    )
    if result.outcome == order_reconcile.ABSENT:
        result = await _watch_exit_for_late_fill(exit_order, pos, since, window_start)
    if result.outcome == order_reconcile.ABSENT:
        logger.warning(
            f"EXIT {exit_order.action.value} {exit_order.quantity} {pos.symbol} [{pos.strategy}] "
            f"attempt {attempt}: late-fill window ended with no copy on the book"
            f"{' (the core still reported one in flight)' if hold_if_clean else '; a resend is safe'}"
        )
        if not hold_if_clean:
            order_reconcile.clear_uncertain(pos.strategy, pos.symbol)
            return TradeResult(status=OrderStatus.ERROR, message="timed out; no copy on the broker")
        result = order_reconcile.Reconciliation(
            order_reconcile.UNCERTAIN,
            detail="the core reported an identical order in flight but none reached the book",
        )
    adopted, why = await _adopt_if_proven(pos, exit_order.action.value, exit_order.quantity, result)
    if adopted is not None:
        return adopted
    order_reconcile.mark_uncertain(
        order_reconcile.UncertainOrder(
            strategy=pos.strategy, symbol=pos.symbol, action=exit_order.action.value,
            quantity=exit_order.quantity, since=since, kind="EXIT",
            watch_until=(window_start or since) + timedelta(seconds=_LATE_FILL_WATCH_SECONDS),
        )
    )
    return await _hold_uncertain_exit(exit_order, pos, why, _candidate_ids(result))


def _candidate_ids(result) -> tuple[str, ...]:
    """Every order the book showed that might be this exit, for the alert and the manual check."""
    ids = ((result.order_id,) if result.order_id else ()) + tuple(result.duplicate_ids)
    return ids + tuple(i for i in result.ambiguous_ids if i not in ids)


async def _position_shows_exit(pos, quantity: int, copies: int) -> tuple[bool, int | None, int]:
    """Does the broker show this strategy's share where `copies` fills of the exit would leave it?

    None from the broker (unreachable) is never a proof.
    """
    sign = 1 if pos.direction == Direction.LONG else -1
    expected = sign * (pos.quantity - quantity * copies)
    own = await tracker.fetch_own_position(pos.symbol, pos.strategy, pos.exchange, pos.product)
    return own is not None and own == expected, own, expected


async def _adopt_if_proven(pos, action: str, quantity: int, result, hold=None):
    """Adopt an order as the confirmed exit only when the broker position shows it.

    (TradeResult, "") when adopted; (None, why) when the exit must stay held. A completed copy is
    adopted with its duplicates counted; one completed copy whose stamp could not be read is adopted
    only when the position shows exactly one exit. Anything else is held: adopting an order that is
    not this exit books a close that was never sent and leaves the position open with no stop.
    """
    if result.outcome == order_reconcile.FILLED:
        candidate, copies, how = result.order_id, 1 + len(result.duplicate_ids), "recovered after timeout"
    elif (
        result.outcome == order_reconcile.UNCERTAIN
        and len(result.ambiguous_ids) == 1
        and len(result.ambiguous_complete_ids) == 1
    ):
        candidate, copies = result.ambiguous_complete_ids[0], 1
        how = "recovered after timeout (order time unreadable; adopted on the broker position)"
    else:
        return None, result.detail
    shown, own, expected = await _position_shows_exit(pos, quantity, copies)
    if not shown:
        return None, (
            f"order(s) {list(_candidate_ids(result))} on the book, but the broker position "
            f"{own} does not show the exit (expected {expected})"
        )
    if hold is not None and order_reconcile.get_uncertain(pos.strategy, pos.symbol) is not hold:
        # Another path settled the hold: its corrective order is not sent twice.
        return None, "the hold was settled by another path"
    order_reconcile.clear_uncertain(pos.strategy, pos.symbol)
    if result.duplicate_ids:
        await _handle_duplicate_exit_fills(pos, action, quantity, result)
    return TradeResult(order_id=candidate, status=OrderStatus.SUCCESS, message=how), ""


async def _watch_exit_for_late_fill(
    exit_order, pos, since: datetime, window_start: datetime | None = None
):
    """Keep reading the book until the late-fill window after `window_start` has run out.

    Copies are matched from `since` (the exit's first send); the window itself is counted from
    `window_start`, the moment of THIS attempt's send (default `since`), so every attempt gets
    a full window.

    A clean read seconds after a timeout is not proof the order never lands: 2026-10-23 SUNPHARMA
    read clean after ~6 s, was resent, and the first copy filled ~14 s after it was sent, so the
    resend opened a long nothing tracked (TVSMOTOR 2026-10-22 the same). Only a book that is still
    clean when the window ends makes a resend safe. The position's stop is already cancelled, so
    the cost of waiting is up to the window without protection.
    """
    remaining = _LATE_FILL_WATCH_SECONDS - (datetime.now(IST) - (window_start or since)).total_seconds()
    if remaining <= 0:
        logger.warning(
            f"EXIT {exit_order.action.value} {exit_order.quantity} {pos.symbol} [{pos.strategy}]: "
            "late-fill window already over before the watch began; treating the book as clean"
        )
        return order_reconcile.Reconciliation(order_reconcile.ABSENT, detail="late-fill window over")
    logger.warning(
        f"EXIT {exit_order.action.value} {exit_order.quantity} {pos.symbol} [{pos.strategy}] timed out "
        f"and the book is clean: watching {remaining:.0f}s for a late fill before any resend"
    )
    return await order_reconcile.reconcile_timed_out_order(
        symbol=exit_order.symbol,
        action=exit_order.action.value,
        quantity=exit_order.quantity,
        since=since,
        fetch_orderbook=fetch_orderbook,
        attempts=max(1, math.ceil(remaining / _EXIT_WATCH_POLL_SECONDS)),
        delay=_EXIT_WATCH_POLL_SECONDS,
        strategy=pos.strategy,
        exclude=_booked_ids_today(exit_order.symbol),
    )


async def _hold_uncertain_exit(
    exit_order, pos, detail: str, order_ids: tuple = (), *, accepted: bool = False,
    sl_cancelled: bool = True, notify: bool = True, fill_unread: bool = False,
) -> TradeResult:
    message = (
        f"UNCERTAIN: {exit_order.action.value} {exit_order.quantity} {pos.symbol} "
        f"[{pos.strategy}] was sent but its outcome could not be confirmed ({detail}); not resent"
    )
    candidates = ", ".join(order_ids) if order_ids else "none found on the book"
    logger.critical(f"EXIT {message}; candidate orders: {candidates}")
    if not notify:
        # The time exit logs its own single line for the strategy (tracker._alert_held_exits).
        return TradeResult(status=OrderStatus.TIMEOUT, message=message)
    if accepted:
        # The broker accepted this order and reports it working: a manual exit would double it.
        text = (
            f"{pos.symbol} [{pos.strategy}]: the exit order {candidates} was accepted but the "
            "broker has not confirmed it yet. The engine is waiting for it and has not placed "
            "another order. Do not exit by hand while that order is still working: cancel it at "
            "the broker first if you want to close by hand."
        )
        if fill_unread:
            text = (
                f"{pos.symbol} [{pos.strategy}]: the exit order {candidates} appears to be filled "
                "but its fill price could not be read. The engine is waiting for the order book and has "
                "not placed another order. Do not exit by hand."
            )
        if sl_cancelled:
            text += " The position's stop-loss was cancelled for this exit."
        logger.warning(text)
        return TradeResult(status=OrderStatus.TIMEOUT, message=message)
    logger.critical(
        f"ORDER UNCONFIRMED: {message}. The stop was cancelled for this exit, so the position is "
        f"UNPROTECTED. Candidate orders: {candidates}. No further orders go out for it until the "
        f"order book confirms the exit. Check the broker order book and the {pos.symbol} position "
        "now: if the exit filled, do nothing; if it did not, exit or place a stop by hand."
    )
    return TradeResult(status=OrderStatus.TIMEOUT, message=message)


async def _handle_duplicate_exit_fills(pos, action: str, quantity: int, result) -> None:
    """Alert on extra completed copies of one exit, and flatten what they opened on proof.

    The extras open a position the engine does not track (2026-10-23 SUNPHARMA: an unplanned long
    of 174 until the 14:45 close). It is closed with ONE opposite MARKET order, and only when the
    broker shows this strategy holding exactly what a correct exit plus the extras would leave.
    Anything else (unreadable, already changed) is alerted for a person. The close is never resent.
    """
    ids = ", ".join(result.duplicate_ids)
    extra = len(result.duplicate_ids) * quantity
    what = f"{pos.symbol} [{pos.strategy}] {action} {quantity}" if pos else f"{action} {quantity}"
    logger.critical(
        f"EXIT {what}: the broker holds extra completed copies (adopted {result.order_id}, extra: {ids})"
    )
    own = expected = None
    proven_ours = False
    if pos is not None:
        # An untagged row (a live broker's book) could be another strategy's own same-size
        # exit, so only copies the book tags with THIS strategy are closed automatically.
        book = await fetch_orderbook() or []
        tags = {
            str(r.get("orderid") or r.get("order_id") or ""): str(r.get("strategy") or "").strip().upper()
            for r in book
            if isinstance(r, dict)
        }
        proven_ours = all(tags.get(oid) == pos.strategy.upper() for oid in result.duplicate_ids)
        sign = 1 if pos.direction == Direction.LONG else -1
        expected = sign * (pos.quantity - quantity) - sign * extra
        own = await tracker.fetch_own_position(pos.symbol, pos.strategy, pos.exchange, pos.product)
    if not proven_ours or own is None or own != expected:
        reason = (
            f"broker position {own}, expected {expected}"
            if proven_ours
            else "the order book does not tag every extra copy with this strategy"
        )
        logger.critical(
            f"DUPLICATE FILLS: {what} filled more than once (adopted {result.order_id}, extra: {ids}). "
            f"Not closed automatically ({reason}): check the broker now."
        )
        return
    opposite = Direction.SHORT if pos.direction == Direction.LONG else Direction.LONG
    close = build_exit_order(
        symbol=pos.symbol, exchange=pos.exchange, quantity=extra, product=pos.product,
        strategy_tag=pos.strategy, direction=opposite,
    )
    outcome = await send_order(close)
    if outcome.status == OrderStatus.SUCCESS:
        logger.critical(f"EXIT {what}: closed the duplicate {extra} with {close.action.value} id={outcome.order_id}")
        return
    logger.critical(
        f"EXIT {what}: closing the duplicate {extra} failed: {outcome.status.value} "
        f"({outcome.message}). Not resent: check the broker now."
    )


def _exit_settled(pos, order_id: str = "") -> TradeResult:
    """The earlier exit was confirmed filled by another path while this one read the book.

    That path records the close from the fill, so this exit sends nothing, saves no row and logs
    no failure. `settled` tells the caller to leave the position to that record. A second order
    beside a filled exit would reverse the position.
    """
    logger.warning(
        f"EXIT {pos.symbol} [{pos.strategy}]: the earlier exit order was confirmed filled at the "
        "broker; no second exit sent, the close is recorded from that fill"
    )
    return TradeResult(
        order_id=order_id,
        status=OrderStatus.TIMEOUT,
        message=f"the earlier exit for {pos.symbol} [{pos.strategy}] was confirmed filled",
        settled=True,
    )


async def _settle_prior_uncertain_exit(exit_order, pos) -> TradeResult | None:
    """Before any new exit order: resolve an earlier exit that was left unconfirmed.

    None means no hold applies and the exit may proceed. A SUCCESS result adopts the earlier
    order as this exit. A TIMEOUT result keeps the hold.
    """
    pending = order_reconcile.get_uncertain(pos.strategy, pos.symbol)
    if pending is None or pending.kind != "EXIT":
        return None
    result = await order_reconcile.reconcile_timed_out_order(
        symbol=pending.symbol,
        action=pending.action,
        quantity=pending.quantity,
        since=pending.since,
        fetch_orderbook=fetch_orderbook,
        attempts=settings.entry_timeout_recovery_attempts,
        delay=settings.entry_timeout_recovery_delay_seconds,
        strategy=pending.strategy,
        exclude=_booked_ids_today(pending.symbol),
    )
    gone = order_reconcile.get_uncertain(pos.strategy, pos.symbol) is not pending
    if gone and result.outcome == order_reconcile.FILLED:
        return _exit_settled(pos, result.order_id)  # another path settled this fill
    if result.outcome == order_reconcile.ABSENT and order_reconcile.watch_open(pending, datetime.now(IST)):
        return await _hold_uncertain_exit(
            exit_order, pos, "the earlier copy may still land: inside its late-fill window"
        )
    if result.outcome == order_reconcile.ABSENT:
        order_reconcile.clear_uncertain(pos.strategy, pos.symbol)
        logger.warning(f"EXIT {pos.symbol}: earlier unconfirmed exit is not on the broker; exiting afresh")
        return None
    if pending.quantity != exit_order.quantity and _candidate_ids(result):
        # The earlier order closed a different size than this exit wants: booking it as this
        # exit would misstate the position. Keep the hold for a person.
        return await _hold_uncertain_exit(
            exit_order, pos,
            f"earlier order {result.order_id or '?'} filled {pending.quantity}, not {exit_order.quantity}",
            _candidate_ids(result),
        )
    adopted, why = await _adopt_if_proven(
        pos, pending.action, pending.quantity, result, hold=pending
    )
    if adopted is not None:
        return adopted
    if order_reconcile.get_uncertain(pos.strategy, pos.symbol) is not pending:
        return _exit_settled(pos, result.order_id)
    return await _hold_uncertain_exit(exit_order, pos, why, _candidate_ids(result))


async def _find_recent_market_exit_fill(order, since: datetime) -> TradeResult | None:
    """Look for a MARKET exit that actually filled on the broker despite a
    client-side TIMEOUT, before anything resends and double-books the exit.

    SUCCESS: a DEFINITE copy (readable stamp at or after `since`, not already booked today).
    TIMEOUT with no order id: only AMBIGUOUS copies exist (unreadable stamp, or one a few
    seconds before `since`), named in the message, or the book could not be read ("order book
    unreadable"); the caller must hold, not adopt or resend.
    None: the book was read and holds no copy.
    """
    from signal_engine.engine.api_client import fetch_orderbook, match_recent_complete_order

    book = await fetch_orderbook()
    if book is None:
        # Not the same as an empty book: only a book that was read can show the close absent.
        return TradeResult(order_id="", status=OrderStatus.TIMEOUT, message="order book unreadable")
    if not book:
        return None
    match = match_recent_complete_order(
        book, order.symbol, order.action.value, order.quantity, since,
        exclude=_booked_ids_today(order.symbol), strategy=order.strategy_tag,
    )
    if match.complete:
        return TradeResult(
            order_id=match.complete[0], status=OrderStatus.SUCCESS, message="recovered after timeout"
        )
    if match.ambiguous:
        return TradeResult(
            order_id="", status=OrderStatus.TIMEOUT,
            message=f"ambiguous copies on the broker, not adopted: {', '.join(match.ambiguous)}",
        )
    return None


async def _book_realised_pnl_delta() -> tuple[float, float]:
    """Snapshot broker realised P&L and return (delta_since_last, new_total).

    The lock prevents a race with check_positions polling concurrently.
    """
    async with tracker._pnl_lock:
        current_realised = await fetch_realised_pnl()
        if current_realised is None:
            # Unknown, not zero: keep the baseline so the next good read books this close.
            logger.warning(
                f"Realised P&L unreadable; booking no portfolio delta, baseline stays "
                f"{tracker._last_realised_pnl:,.2f}"
            )
            return 0.0, tracker._last_realised_pnl
        pnl_delta = current_realised - tracker._last_realised_pnl
        tracker._last_realised_pnl = current_realised
    return pnl_delta, current_realised


def _hold_minutes(pos) -> int:
    """Minutes the position has been open, or 0 if entry time is unknown."""
    if not hasattr(pos, "entry_time"):
        return 0
    return int((datetime.now(IST) - pos.entry_time).total_seconds() / 60)


async def _hold_accepted_exit(
    pos, exit_qty: int, is_full_exit: bool, tp_level, trade_result, exit_order, sent_at, why: str,
    sl_cancelled: bool = False, fill_unread: bool = False,
) -> None:
    """Hold an accepted exit whose outcome is unknown, exactly as a timed-out exit is held.

    Registered with the same registry the timed-out exit uses (no watch window: only a readable
    order book releases it), so the sweeper settles it, no stop is placed beside it, and the
    operator gets the same alert. The position stays registered and unchanged.
    """
    pos.claimed_exit = (tp_level or "EXIT") if is_full_exit else ""
    pos.exit_pending = False
    order_reconcile.mark_uncertain(
        order_reconcile.UncertainOrder(
            strategy=pos.strategy, symbol=pos.symbol, action=exit_order.action.value,
            quantity=exit_qty, since=sent_at, kind="EXIT",
            tp_level=(tp_level or "") if not is_full_exit else "",
        )
    )
    await _hold_uncertain_exit(
        exit_order, pos, why, (trade_result.order_id,), accepted=True, sl_cancelled=sl_cancelled,
        fill_unread=fill_unread,
    )


async def _exit_not_proven_filled(
    pos, exit_qty: int, is_full_exit: bool, tp_level, trade_result, *, sl_cancelled: bool,
    exit_order, sent_at,
) -> bool:
    """For an accepted exit with no readable fill price: True when the close may be booked.

    The order's own status decides. rejected / cancelled: the exit did not happen, nothing is
    booked and the normal failure handling runs (position stays, stop comes back). complete:
    booked. Anything else (working, pending, unreadable): booked only when the broker position
    already shows what this exit leaves; otherwise the exit is held as an uncertain order.
    """
    status = (await fetch_order_status(trade_result.order_id, pos.strategy)).lower()
    if status in ("rejected", "cancelled", "cancel"):
        word = "rejected" if status == "rejected" else "cancelled"
        logger.error(
            f"EXIT order {trade_result.order_id} for {pos.symbol} was accepted but then {word} by "
            "the broker: nothing booked, position stays"
        )
        refused = TradeResult(
            order_id=trade_result.order_id,
            status=OrderStatus.REJECTED,
            message=f"the broker {word} the exit order after accepting it",
        )
        await _handle_exit_order_failure(pos, refused, stop_cancelled=sl_cancelled)
        return False
    if status in ("complete", "filled"):
        return True
    own = await tracker.fetch_own_position_proven(pos.symbol, pos.strategy, pos.exchange, pos.product)
    sign = 1 if pos.direction == Direction.LONG else -1
    expected = 0 if is_full_exit else sign * (pos.quantity - exit_qty)
    if (
        own is not None
        and own == expected
        and not tracker.other_strategy_exit_in_flight(
            pos.symbol, pos.exchange, pos.product, pos.strategy
        )
    ):
        return True
    why = (
        f"order {trade_result.order_id} was accepted but its status is {status or 'unreadable'} and "
        f"the broker position is {'unreadable' if own is None else own}"
    )
    await _hold_accepted_exit(
        pos, exit_qty, is_full_exit, tp_level, trade_result, exit_order, sent_at, why,
        sl_cancelled=sl_cancelled,
    )
    return False


def _other_strategy_holds(pos) -> bool:
    """True when another strategy tracks a position on this leg's netted broker position."""
    return any(
        p.strategy != pos.strategy
        and (p.symbol, p.exchange, p.product) == (pos.symbol, pos.exchange, pos.product)
        for p in tracker._positions.values()
    )


async def _read_exit_fill_once(order_id: str, pos) -> float | None:
    """One order-specific fill read, no retry and no sleep; None when it gives no price."""
    try:
        return await fetch_order_fill_price(order_id, pos.strategy, max_attempts=1)
    except Exception:
        logger.exception(f"Could not read the fill price of exit order {order_id} for {pos.symbol}")
        return None


async def _book_exit_result(
    signal, pos, tp_level, exit_qty: int, is_full_exit: bool, trade_result,
    *, sl_cancelled: bool = False, exit_order=None, sent_at=None,
) -> bool:
    """Book P&L for a filled exit order.

    Returns False when the exit has already been fully finalised and the caller must
    skip the DB save (the defensive invalid-remainder conversion), True otherwise. It also
    returns False, booking nothing, when the accepted order turns out refused or its outcome is
    not known (see _exit_not_proven_filled).
    """
    logger.info(f"EXIT order placed for {pos.symbol}: id={trade_result.order_id} qty={exit_qty}")

    fill_price = await fetch_order_fill_price(trade_result.order_id, pos.strategy)
    if fill_price is None:
        # Accepted is not filled: without the order's own price, ask its status before booking.
        if exit_order is None:
            exit_order = build_exit_order(
                symbol=pos.symbol, exchange=pos.exchange, quantity=exit_qty, product=pos.product,
                strategy_tag=pos.strategy, direction=pos.direction,
            )
        if sent_at is None:
            sent_at = datetime.now(IST).replace(microsecond=0) - timedelta(seconds=5)
        # Read before the awaits below: a sibling closing meanwhile still moved the snapshot.
        shared = _other_strategy_holds(pos)
        if not await _exit_not_proven_filled(
            pos, exit_qty, is_full_exit, tp_level, trade_result,
            sl_cancelled=sl_cancelled, exit_order=exit_order, sent_at=sent_at,
        ):
            return False
        # The order may be complete now: one more read of its own fill (BUG-053).
        fill_price = await _read_exit_fill_once(trade_result.order_id, pos)
        if fill_price is None and (shared or _other_strategy_holds(pos)):
            # The account-wide realised change would include the other strategy's close.
            logger.warning(
                f"EXIT {pos.symbol} [{pos.strategy}]: the fill price of order "
                f"{trade_result.order_id} could not be read and another strategy also holds "
                f"{pos.symbol}, so the account's realised P&L cannot be split between them. "
                "Nothing is booked for this exit now: it is kept pending and booked when the "
                "order book shows it, from the order's own fill if that can be read."
            )
            why = (
                f"order {trade_result.order_id} may have filled but its fill price could not be "
                f"read, and another strategy also holds {pos.symbol}"
            )
            await _hold_accepted_exit(
                pos,
                exit_qty,
                is_full_exit,
                tp_level,
                trade_result,
                exit_order,
                sent_at,
                why,
                sl_cancelled=sl_cancelled,
                fill_unread=True,
            )
            return False

    pnl_delta, current_realised = await _book_realised_pnl_delta()
    logger.info(
        f"EXIT PnL for {pos.symbol}: delta={pnl_delta:,.2f} (realised={current_realised:,.2f})"
    )

    base_price = pos.fill_price or pos.entry_price
    hold_min = _hold_minutes(pos)
    # The signal's TP is only the price the exit was ASKED for; a MARKET order fills at the
    # live price. Prefer the order's own confirmed fill for both the booked price and the P&L:
    # the portfolio-wide realised delta above also absorbs every other close that landed since
    # the last snapshot (PY RELIANCE 2026-10-01 was booked +1,871.0 against +1,362.1 true).
    approx_exit_price = signal.tp if signal.tp and signal.tp > 0 else None
    if fill_price and base_price:
        approx_exit_price = fill_price
        pnl_delta = leg_pnl(pos.direction, base_price, fill_price, exit_qty)
        logger.info(
            f"EXIT fill for {pos.symbol}: {fill_price:.2f} -> leg pnl {pnl_delta:,.2f} "
            "(from the order's own fill, not the portfolio delta)"
        )
    else:
        logger.warning(
            f"EXIT fill price unavailable for {pos.symbol} order {trade_result.order_id}: "
            f"booking the broker realised delta {pnl_delta:,.2f} instead (may include other closes)"
        )

    if is_full_exit or pos.quantity - exit_qty <= 0:
        # book_close() files pos.sl_order_id as the order that closed the position. The stop was
        # cancelled by _cancel_sl_before_exit() but its id is still there, so without this the
        # EXIT row carries the dead stop's id and the ledger cannot match the real exit fill
        # (ETERNAL 2026-10-06). Same hand-off the no-progress exit does for its own order.
        pos.sl_order_id = trade_result.order_id

    if is_full_exit:
        # book_close advances the day counters and the realised-P&L snapshot.
        await _finalize_full_exit(
            signal,
            pos,
            tp_level,
            pnl_delta,
            hold_min,
            approx_exit_price,
            current_realised,
        )
        await tracker.maybe_send_day_summary()
        return True

    remaining = pos.quantity - exit_qty
    if remaining <= 0:
        await _finalize_invalid_partial(
            signal,
            pos,
            tp_level,
            exit_qty,
            pnl_delta,
            current_realised,
            hold_min,
            approx_exit_price,
        )
        return False

    await _finalize_partial_exit(
        pos,
        tp_level,
        exit_qty,
        remaining,
        pnl_delta,
        base_price,
        hold_min,
        override_sl=_ladder_sl_override(signal),
    )
    # Partial exit: accumulate P&L only — the trade is counted at its final close.
    tracker.record_exit(
        pnl=pnl_delta,
        is_partial=True,
        new_realised_pnl=current_realised,
    )
    # Each completed leg reaches the risk counters once, at its own P&L (the final close books
    # only its own leg). The position stays open, so no slot is freed here.
    risk_engine.record_partial_close(pnl_delta, strategy=pos.strategy)
    # A partial leg's row is written by the plain save() below, not book_close() - it is
    # the ONLY persisted row for this leg (see the comment in _handle_exit_locked). Without
    # this, that row carries the raw TP-HIT alert's own context (empty) and result.fill_price
    # (never set for exit orders - only entries fetch it), so trades.db silently drops this
    # leg's pnl entirely. Confirmed 2026-09-22: INFY's 88-share partial leg (order
    # 26092281366297) landed with fill_price=NULL, context={} - the EOD ledger's own
    # engine-side P&L total then undercounted the round trip by this leg's pnl, which is
    # exactly the gap the day's reconciliation check flagged. Mirrors what book_close()
    # already attaches for a full exit (exit_price=approx_exit_price, pnl=total_pnl).
    trade_result.fill_price = approx_exit_price
    # "partial" tells db.fetch_day_trades() this row is one leg: the final close's pnl is
    # cumulative and already contains it, so the row must not be counted again.
    # sl_after: the stop the runner now rests on, so a restart can put it back (E-12).
    signal.context = {
        "pnl": pnl_delta, "exit_types": [tp_level or "TP"], "partial": True, "sl_after": pos.sl,
    }
    return True


async def _finalize_full_exit(
    signal,
    pos,
    tp_level,
    pnl_delta: float,
    hold_min: int,
    approx_exit_price,
    current_realised: float,
) -> None:
    """Book the close, unregister the position, and free the risk slot."""
    await tracker.book_close(
        pos,
        pnl_delta=pnl_delta,
        exit_price=approx_exit_price,
        exit_types=pos.exit_types + [tp_level or "EXIT"],
        hold_minutes=hold_min,
        max_trades=settings.max_trades_per_day,
        new_realised_pnl=current_realised,
    )
    tracker.unregister(signal.symbol, signal.strategy)
    risk_engine.record_close(pnl=pnl_delta, strategy=pos.strategy, symbol=pos.symbol)
    # exit_pending does not need clearing — position is unregistered


async def _finalize_invalid_partial(
    signal,
    pos,
    tp_level,
    exit_qty: int,
    pnl_delta: float,
    current_realised: float,
    hold_min: int,
    approx_exit_price,
) -> None:
    """Defensive: a partial exit that leaves no shares is booked as a full close."""
    logger.warning(
        f"Partial exit produced invalid remainder {pos.quantity - exit_qty} for {pos.symbol} "
        f"(qty={pos.quantity}, exit_qty={exit_qty}), converting to full exit"
    )
    await tracker.book_close(
        pos,
        pnl_delta=pnl_delta,
        exit_price=approx_exit_price,
        exit_types=pos.exit_types + [tp_level or "EXIT"],
        hold_minutes=hold_min,
        max_trades=settings.max_trades_per_day,
        new_realised_pnl=current_realised,
    )
    tracker.unregister(signal.symbol, signal.strategy)
    risk_engine.record_close(pnl=pnl_delta, strategy=pos.strategy, symbol=pos.symbol)
    await tracker.maybe_send_day_summary()


async def _finalize_partial_exit(
    pos,
    tp_level,
    exit_qty: int,
    remaining: int,
    pnl_delta: float,
    base_price: float,
    hold_min: int,
    override_sl: float | None = None,
) -> None:
    """Reduce the tracked qty and re-protect the runner."""
    pos.quantity = remaining
    pos.sl_order_id = ""  # clear old SL id — will be updated below if re-placement succeeds
    logger.info(f"Partial exit: {pos.symbol} exited {exit_qty}, remaining {remaining}")

    await _replace_runner_sl(pos, remaining, tp_level, override_sl=override_sl)

    # Accumulate partial P&L and record exit label for final TradeRecord
    pos.realized_pnl += pnl_delta
    pos.exit_types.append(tp_level or "TP")
    pos.exit_pending = False  # partial exit done — allow next TP signal


# Trigger tags are FAMILY-VARIANT, e.g. "VAH-RT", "PDH-BRK", "IBL-REJ". Only the family
# names a level, and the entry alert carries that level's price under one of these keys.
#
# The value-area families are why this is a MAP and not a tuple. breakout.pine emits the
# previous session's value area P-prefixed -- PVAH / PPOC / PVAL -- so its lines cannot be
# confused with TradingView's native Session Volume Profile, which plots the CURRENT day's
# VAH/POC/VAL. The trigger tag stayed bare ("VAH-RT"), so family and context key differ for
# exactly those three. Looking up context["vah"] silently missed every value-area runner and
# dropped it onto the TP1-buffer fallback.
_LEVEL_CONTEXT_KEYS = {
    "ORH": "orh",
    "ORM": "orm",
    "ORL": "orl",
    "IBH": "ibh",
    "IBM": "ibm",
    "IBL": "ibl",
    "VAH": "pvah",
    "POC": "ppoc",
    "VAL": "pval",
    "PDH": "pdh",
    "PDL": "pdl",
}


def structural_runner_sl(direction, entry_price: float, tp: float, context: dict):
    """Where the runner's stop belongs after a partial exit, or None to use the R-based rule.

    The trade's thesis is "price accepted beyond <level>". If price falls back through that
    level the thesis is dead, and that — not a fixed fraction of R — is the honest exit. The
    result is floored at entry so a position that has already banked half can never come back
    as a loser.

    Returns None for a plain ORB breakout (no key level behind it) or when the alert did not
    carry a usable price for the triggering family, leaving the caller on the TP1-buffer rule.
    """
    trigger = (context or {}).get("trigger", "")
    family = trigger.split("-")[0].upper() if trigger else ""
    key = _LEVEL_CONTEXT_KEYS.get(family)
    if key is None:
        return None
    # The bare family name is accepted as a fallback so an alert predating the P-prefix
    # rename still resolves. Never the other way round: the prefixed key is authoritative.
    raw = context.get(key, context.get(family.lower()))
    try:
        level = float(raw)
    except (TypeError, ValueError):
        return None
    if level <= 0:
        return None
    # Never worse than break-even, in either direction.
    return max(level, entry_price) if direction == Direction.LONG else min(level, entry_price)


_TP_LEVEL_R_MULTIPLIERS = {"TP1": 1.0, "TP1.5": 1.5, "TP2": 2.0, "TP3": 3.0}


def _tp_level_price(pos, tp_level: str) -> float | None:
    """Price of a named TP level, derived from TP1's R-distance. None if not computable."""
    multiplier = _TP_LEVEL_R_MULTIPLIERS.get((tp_level or "").upper())
    if multiplier is None or pos.tp <= 0 or pos.entry_price <= 0:
        return None
    r_distance = abs(pos.tp - pos.entry_price)
    if r_distance <= 0:
        return None
    if pos.direction == Direction.LONG:
        return pos.entry_price + multiplier * r_distance
    return pos.entry_price - multiplier * r_distance


def _ladder_sl_override(signal) -> float | None:
    """The Ladder's effective stop carried on a runner-generated EXIT, else None.

    Only a positive finite number in a dict context counts; anything else (Pine alerts, test
    doubles) falls through to the structural/ratchet rules.
    """
    ctx = getattr(signal, "context", None)
    if not isinstance(ctx, dict):
        return None
    value = ctx.get("ladder_sl")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


async def _replace_runner_sl(
    pos, remaining: int, tp_level: str | None = None, override_sl: float | None = None
) -> None:
    """Re-place the runner's SL after a partial TP exit.

    With `override_sl` (the runner Ladder's effective stop) that price is used instead of the
    rules below, so a runner-managed position has exactly one stop rule. It still only ever
    tightens, and goes through the same placement and failure logging.

    Prefers the structural stop (the level that triggered the entry, floored at break-even);
    falls back to TP1 - tp1_runner_sl_buffer x R for signals with no key level behind them.

    With `use_extended_runner_tiers` enabled, the buffer anchors to whichever TP level was
    just hit (TP1 -> TP1.5 -> TP2) instead of always TP1, and the result never loosens the SL
    already in place — each further partial exit only ever tightens the runner's stop.

    The buffer itself scales with the anchor's own R-multiple (1.0 at TP1, 2.0 at TP2, ...)
    so the stop keeps the same proportional headroom below whichever level it is guarding —
    a flat TP1-sized buffer would sit proportionally tighter, and more exposed to a stop-hunt
    wick, against a level further out (e.g. only 15% of TP2's own distance vs 30% of TP1's).
    """
    if not multi_tp_active(settings, pos.strategy, pos.direction):
        # Book-all (multi_tp_enabled false, or this side not in multi_tp_sides): no partial
        # exit exists, so no runner stop.
        logger.warning(
            f"Runner SL for {pos.symbol} skipped: multi-TP is off for {pos.strategy} {pos.direction}"
        )
        return

    target = _runner_sl_target(pos, tp_level, override_sl)
    if target is None:
        return
    new_sl_price, anchor_level = target
    await _place_runner_sl(pos, remaining, tp_level, new_sl_price, anchor_level)


def _runner_sl_target(
    pos, tp_level: str | None = None, override_sl: float | None = None
) -> tuple[float, str] | None:
    """The runner's stop price and the rule that chose it, or None when no sane stop exists.

    Pure: places nothing and changes nothing. The caller has already checked multi_tp_active.
    Shared by the on-time partial exit and the late-confirmed one, so both land on one price.
    """
    is_long = pos.direction == Direction.LONG
    tighter = max if is_long else min

    if override_sl is not None:
        return (tighter(override_sl, pos.sl) if pos.sl else override_sl), "ladder"

    if not pos.entry_price or pos.entry_price <= 0:
        # Restart-fallback recovery with no audit trail leaves entry=0; every price derived
        # from it is garbage (TCS 2026-10-01: a "runner SL" at 1464 on a 2091 stock).
        logger.warning(
            f"Runner SL for {pos.symbol} skipped: entry price unknown, no sane stop can be derived"
        )
        return None

    structural_sl = structural_runner_sl(
        pos.direction, pos.entry_price, pos.tp, getattr(pos, "context", None) or {}
    )

    # The R-based candidate, computed whether or not a structural stop exists so the two can
    # be compared. Without extended tiers it always anchors to TP1, which is the historical rule.
    ratchet_sl = None
    ratchet_level = "TP1"
    if pos.tp and pos.tp > 0:
        risk_distance = abs(pos.tp - pos.entry_price)
        anchor_price = pos.tp
        anchor_multiplier = 1.0
        if settings.use_extended_runner_tiers and tp_level:
            ratcheted_anchor = _tp_level_price(pos, tp_level)
            ratcheted_multiplier = _TP_LEVEL_R_MULTIPLIERS.get((tp_level or "").upper())
            if ratcheted_anchor is not None and ratcheted_multiplier is not None:
                anchor_price = ratcheted_anchor
                ratchet_level = tp_level.upper()
                anchor_multiplier = ratcheted_multiplier
        buffer = runner_sl_buffer(settings, pos.strategy) * risk_distance * anchor_multiplier
        ratchet_sl = anchor_price - buffer if is_long else anchor_price + buffer

    if structural_sl is None:
        # Plain ORB breakout: no key level behind the trade, so the R-based rule is the whole
        # answer. Unchanged from the original behaviour, including with the flag off.
        if ratchet_sl is not None:
            anchor_level = ratchet_level
            new_sl_price = ratchet_sl
        else:
            anchor_level = "entry"
            new_sl_price = pos.entry_price
    else:
        anchor_level = "structural"
        new_sl_price = structural_sl
        # structural_runner_sl() is a FLOOR, not the answer. It returns a price for every
        # key-level trigger and is floored at break-even, so taking it verbatim pinned every
        # BREAKOUT runner at entry for the life of the trade and made the ratchet reachable
        # only for plain ORB breakouts — the one strategy it was NOT written for. Harmless
        # while TP2 closed the position outright; a real leak once extended tiers hold 35%
        # past TP2 behind a break-even stop after price has already run 2R.
        # See breakout.md 2026-09-06, Finding 2.
        if settings.use_extended_runner_tiers and ratchet_sl is not None:
            best = tighter(structural_sl, ratchet_sl)
            if best != structural_sl:
                anchor_level = ratchet_level
                new_sl_price = best

    # A stop only ever tightens. Guards the gap-through case too: one 5-min bar can span
    # TP1..TP3 and breakout.pine emits a single alert for the best level reached, so the
    # engine can see TP2 while pos.sl is still the original loss-side stop. Skipped for the
    # entry fallback, which has neither a level nor a TP to reason from and is left exactly
    # as it was.
    have_priced_stop = structural_sl is not None or ratchet_sl is not None
    if settings.use_extended_runner_tiers and have_priced_stop and pos.sl:
        new_sl_price = tighter(new_sl_price, pos.sl)

    return new_sl_price, anchor_level


async def _place_runner_sl(
    pos, remaining: int, tp_level: str | None, new_sl_price: float, anchor_level: str
) -> None:
    """Place the runner's SL-M at `new_sl_price` and keep the tracked position in step."""
    logger.info(
        f"Runner SL for {pos.symbol}: {anchor_level} {new_sl_price:.2f} "
        f"(entry {pos.entry_price:.2f}, tp_level={tp_level})"
    )
    if not (settings.bracket_enabled and new_sl_price > 0):
        return

    sl_result = await place_sl_order(
        symbol=pos.symbol,
        exchange=pos.exchange,
        direction=pos.direction,
        quantity=remaining,
        sl_price=new_sl_price,
        product=pos.product,
        strategy_tag=pos.strategy,
        owner=getattr(pos, "entry_order_id", "") or "",
        reconcile=True,  # BUG-059 quantity guard; the executor applies it in the sandbox only
    )
    if sl_result.status == OrderStatus.SUCCESS:
        pos.sl = new_sl_price  # update tracked SL so time_exit and check_positions stay consistent
        pos.sl_order_id = sl_result.order_id
        kept_level = adopted_stop_level(sl_result.order_id)
        if kept_level is not None:
            # Sandbox (BUG-059): a stop of this quantity was already working and was kept at its
            # own level instead of sending a second one. Track the level that actually protects.
            pos.sl = kept_level
            logger.warning(
                f"Runner SL for {pos.symbol}: kept the working stop at {kept_level:.2f} instead of "
                f"moving it to {new_sl_price:.2f} [{pos.strategy}]"
            )
        logger.info(
            f"SL moved to {anchor_level}-buffer {new_sl_price:.2f} (tp={pos.tp}, buf={runner_sl_buffer(settings, pos.strategy)}R) "
            f"for {pos.symbol} remaining {remaining} qty: id={sl_result.order_id}"
        )
    else:
        # BUG-059 (sandbox only): checked straight after the await, nothing awaited in between.
        if sandbox_stop_rules() and stop_outcome_unknown(
            pos.strategy, pos.symbol, pos.direction, remaining, new_sl_price
        ):
            # The new stop may still land at new_sl_price. Track that level so the tracker's
            # retry looks for it, and never sends a stop at the old level beside it. A clear
            # refusal (nothing of this shape is outstanding) keeps the old level, as before.
            pos.sl = new_sl_price
            logger.error(
                f"Runner SL for {pos.symbol}: the broker has not confirmed the new stop at "
                f"{new_sl_price:.2f} yet; watching for it at that level [{pos.strategy}]"
            )
        logger.error(
            f"SL re-placement failed for {pos.symbol} remaining {remaining} qty — "
            f"position unprotected until TP1.5/time-exit [{pos.strategy}]: {sl_result.message}"
        )


async def _handle_exit_order_failure(pos, trade_result, stop_cancelled: bool = False) -> None:
    """Exit order could not be placed — reconcile against the broker before alarming.

    The SL may have fired in the window between our SL cancel attempt and this exit
    order (race condition on fast reversals). If already flat, clean up silently.
    """
    logger.error(f"EXIT order failed for {pos.symbol}: {trade_result.message}")
    broker_qty = await tracker.fetch_own_position(
        pos.symbol,
        pos.strategy,
        pos.exchange,
        pos.product,
    )
    if broker_qty == 0:
        # openposition's 0 is also a missing row or a failed read: only a book row proves flat.
        broker_qty = await tracker.fetch_own_position_proven(
            pos.symbol, pos.strategy, pos.exchange, pos.product
        )
    if broker_qty == 0:
        # The stop most likely fired while the exit was being retried. Do not unregister and do
        # not record a close of 0.0 here: that dropped a real loss from the ledger and from the
        # daily-loss counter. The poll books it with the stop's own fill and P&L (I4), as it
        # does for any stop hit; the position is released for it and left registered.
        pos.exit_pending = False
        if tracker.find_position(pos.symbol, pos.strategy) is pos:
            logger.info(
                f"EXIT failed but broker position is already 0 for {pos.symbol} "
                "— SL likely fired. Leaving the close for the tracker poll to book."
            )
        else:
            # A position rebuilt from the broker after a restart is never registered, so the poll
            # cannot see it and nothing else would free its slot in the persisted risk store.
            # Release the slot as before. The loss is not booked: there is no stop fill to price
            # it from, and a portfolio-delta estimate is the defect recorded in
            # ACCOUNTING-DEFECT-2026-09-ESTIMATED-EXIT-PNL.md.
            logger.warning(
                f"EXIT failed and the broker is flat for {pos.symbol}, but the position is not "
                "tracked (rebuilt after a restart): releasing its risk slot with no P&L booked"
            )
            risk_engine.record_close(pnl=0.0, strategy=pos.strategy, symbol=pos.symbol)
    else:
        # Position still open (broker_qty > 0 for LONG, < 0 for SHORT, -1 for API error).
        # Clear exit_pending so the next TP/EXIT signal can retry.
        pos.exit_pending = False
        logger.error(
            f"EXIT FAILED {pos.symbol} [{pos.strategy}]: the broker position is still open "
            f"(qty {broker_qty}): {trade_result.message}"
        )
        if (
            stop_cancelled
            and pos.sl_order_id
            and order_reconcile.get_uncertain(pos.strategy, pos.symbol) is None
        ):
            # The stop was cancelled for an exit that then failed outright (the order book shows no
            # copy): the position is open and naked. Clearing the dead id lets the poll re-place it.
            pos.sl_order_id = ""
            pos.sl_retry_count = 0
            pos.last_sl_retry_at = None
            logger.critical(f"EXIT failed for {pos.symbol} [{pos.strategy}] after its stop was cancelled: re-protecting")


async def _decline(signal, stage: str, reason: str) -> None:
    """Record a signal the engine refused before sending an order.

    EXITs are recorded too (2026-09-11). They used to be skipped on the reasoning that an
    unmatched EXIT is "a reconciliation problem, not a trade that did not happen" - true, but
    it meant a signal could arrive in a Telegram channel, be acted on by nobody, and leave NO
    TRACE ANYWHERE. Both of that day's BREAKOUT signals were exactly this: an SL HIT for BPCL
    and a TP1 HIT for INDUSINDBK, for positions the engine never held. A strategy-by-strategy
    review built from trades.db reported BREAKOUT as having produced zero signals.

    Counting is protected by the stage/direction on the row, not by dropping the row: a
    review that wants entries only filters `direction IN ('LONG','SHORT')`, which it must do
    anyway to separate entries from exits.
    """
    save_declined(signal, stage=stage, reason=reason)


def _entry_token(signal) -> str:
    """Identity of one in-flight entry, for its position-slot reservation."""
    return f"{signal.strategy}:{signal.symbol}:{id(signal)}"


def _watch_token(strategy: str, symbol: str) -> str:
    """Identity of a watched (unconfirmed) entry's slot reservation: one per strategy and symbol."""
    return f"watch:{strategy}:{symbol}"


#: Same-direction claims of strategies that set runner.strategies max_open_per_direction:
#: claim token -> (strategy, symbol, direction). A claim is taken in the same synchronous step as
#: the risk gates and held until the position is registered in the tracker or the entry ends
#: without one, so an entry is never invisible to the cap in between. Empty for every other strategy.
_direction_claims: dict[str, tuple[str, str, Direction]] = {}


def _max_open_per_direction(strategy: str) -> int | None:
    """The strategy's same-direction position cap, or None (no cap: the default)."""
    runner = getattr(settings, "runner", None)
    entry = runner.strategies.get(strategy.upper()) if runner is not None else None
    return getattr(entry, "max_open_per_direction", None)


def _claim_direction_slot(token: str, signal) -> None:
    """Count an entry against its strategy's same-direction cap. No-op without a cap."""
    if _max_open_per_direction(signal.strategy) is None:
        return
    _direction_claims.setdefault(
        token, (signal.strategy.upper(), signal.symbol.upper(), signal.direction)
    )


def _release_direction_slot(token: str) -> None:
    """Drop a same-direction claim. Idempotent."""
    _direction_claims.pop(token, None)


def _same_direction_symbols(strategy: str, direction) -> set[str]:
    """Symbols this strategy holds or is entering in `direction`: tracked positions plus claims.

    Deduplicated by symbol, so an entry registered in the tracker whose claim is not yet released
    counts once. Synchronous, so a caller can check and claim with no await in between.
    """
    tag = strategy.upper()
    symbols = {
        p.symbol.upper()
        for p in tracker.tracked_positions()
        if p.strategy.upper() == tag and p.direction == direction
    }
    symbols.update(sym for s, sym, d in _direction_claims.values() if s == tag and d == direction)
    return symbols


def _hold_watched_entry_slot(signal, since: datetime | None = None) -> None:
    """Keep the slot of an entry whose fate is unknown reserved while it is watched.

    The entry's own reservation is released when the send returns. Without this a competing entry
    could take the slot, and a late fill adopted afterwards would leave the account over its cap.
    `since` dates the hold: carried past midnight it keeps its position slot but stops counting
    against the new day's trades-per-day cap (risk.reserve_entry).
    """
    risk_engine.reserve_entry(
        _watch_token(signal.strategy, signal.symbol), signal.strategy, signal.symbol,
        since=since.date() if since is not None else None,
    )
    _claim_direction_slot(_watch_token(signal.strategy, signal.symbol), signal)


def _clear_unresolved(strategy: str, symbol: str) -> None:
    """Drop an unconfirmed order's hold and, for a watched entry, release its reserved slot.

    The release comes first and nothing awaits between it and an adoption's record_trade, so the
    slot is never visible as free in between.
    """
    risk_engine.release_entry(_watch_token(strategy, symbol))
    _release_direction_slot(_watch_token(strategy, symbol))
    order_reconcile.clear_uncertain(strategy, symbol)


def _entry_hold_record(pending) -> dict:
    """The durable timeout_hold dict for a held entry (stored in the TIMEOUT row's context)."""
    return {
        "state": pending.state,
        "since": pending.since.isoformat(),
        "quantity": pending.quantity,
        "exchange": pending.exchange,
        "product": pending.product,
        "side": pending.action,
        "direction": "LONG" if str(pending.action).upper() == "BUY" else "SHORT",
        "strategy": pending.strategy,
        "symbol": pending.symbol,
        "evidence": pending.evidence,
    }


def _begin_entry_hold(
    signal, order, since: datetime, *, state: str, watch_until: datetime | None = None,
    evidence: str = "",
):
    """Register a held ENTRY: registry, slot, direction claim, instrument block (no durable row yet)."""
    exchange = str(getattr(order, "exchange", "") or getattr(signal, "exchange", "") or "").upper()
    pending = order_reconcile.UncertainOrder(
        strategy=signal.strategy, symbol=signal.symbol, action=order.action.value,
        quantity=order.quantity, since=since, kind="ENTRY", signal=signal, order=order,
        watch_until=watch_until, state=state, exchange=exchange,
        product=str(getattr(signal, "product", "") or ""), evidence=evidence,
    )
    order_reconcile.mark_uncertain(pending)
    _hold_watched_entry_slot(signal, since)
    UNRESOLVED_BROKER_IDENTITIES.add(unresolved_identity_key(signal.symbol, exchange))
    return pending


def _persist_entry_hold(pending, row_id) -> None:
    """Attach the hold to its TIMEOUT row (durable, survives restart and day rollover)."""
    if not isinstance(row_id, int) or order_reconcile.get_uncertain(pending.strategy, pending.symbol) is not pending:
        if order_reconcile.get_uncertain(pending.strategy, pending.symbol) is pending:
            logger.critical(
                f"ENTRY HOLD {pending.symbol} [{pending.strategy}] has NO durable row (save failed): "
                "it cannot be resolved by --resolve-entry and a restart loses it. Check the broker."
            )
        return
    pending.row_id = row_id
    if not _db.update_timeout_hold(row_id, _entry_hold_record(pending)):
        logger.critical(
            f"ENTRY HOLD {pending.symbol} [{pending.strategy}] row {row_id} could NOT be persisted: "
            "a restart would lose this hold. Check the broker."
        )
    _report_entry_hold(pending, "ENTRY HOLD OPENED")


def _report_entry_hold(pending, headline: str) -> None:
    """CRITICAL line naming everything an operator needs to reconcile the hold."""
    today = datetime.now(IST).date()
    across = f" HELD ACROSS DAY (since {pending.since.date()})" if pending.since.date() != today else ""
    logger.critical(
        f"{headline}{across}: strategy={pending.strategy} symbol={pending.symbol} "
        f"exchange={pending.exchange} side={pending.action} qty={pending.quantity} "
        f"state={pending.state} since={pending.since.isoformat()} row_id={pending.row_id} "
        f"evidence={pending.evidence or 'none'}. No new entry on this instrument; reconcile at the broker "
        "then: python -m signal_engine.intake.ingest_outbox --resolve-entry ROW_ID ..."
    )


def _report_entry_holds_aggregate(now: datetime) -> None:
    """ONE aggregate line per sweep pass while any entry hold is unresolved (rate limited)."""
    holds = order_reconcile.entry_holds()
    if holds and order_reconcile.aggregate_due(now, _UNRESOLVED_ALERT_SECONDS):
        listed = "; ".join(
            f"{h.strategy}/{h.symbol}/{h.exchange}/{h.action} {h.quantity} {h.state} "
            f"since={h.since.isoformat()} row_id={h.row_id} evidence={h.evidence or 'none'}"
            for h in holds
        )
        logger.critical(f"Unresolved entry holds: count={len(holds)}: {listed}")


async def _handle_entry(signal) -> None:
    """Handle a LONG/SHORT entry signal — the existing ORB pipeline.

    Pipeline: symbol rules -> risk gates -> capital -> size -> build_order -> send ->
    bracket -> fill check -> track -> save

    The risk gate reserves a position slot for this entry. The reservation is released on
    every exit, and converted into a recorded trade just before _establish_position.
    """
    if await _entry_product_conflict(signal):
        return
    if await _entry_halted(signal):
        return
    if await _entry_after_time_exit(signal):
        return
    if await _entry_rejected_by_symbol_rules(signal):
        return
    if await _entry_rejected_by_trade_policy(signal):
        return
    if not await _entry_passes_risk_gates(signal):
        return

    try:
        await _place_reserved_entry(signal)
    finally:
        risk_engine.release_entry(_entry_token(signal))
        # Released only here, after _establish_position has registered the position (or the entry
        # ended without one), so the same-direction cap never sees the entry as gone in between.
        _release_direction_slot(_entry_token(signal))


async def _place_reserved_entry(signal) -> None:
    """Size, send and establish an entry whose position slot is already reserved."""
    if await _entry_held_by_unresolved_order(signal):
        return

    capital = await _resolve_entry_capital(signal)
    if capital is None:
        return

    # Use day-start capital for equal risk per trade (cached per-strategy on first
    # fetch of day — each strategy gets its own isolated capital pool)
    sizing_capital = risk_engine.get_sizing_capital(capital, signal.strategy)
    logger.info(f"Capital: live={capital:,.2f} sizing={sizing_capital:,.2f} INR")

    sized = await _resolve_entry_quantity(signal, capital, sizing_capital)
    if sized is None:
        return
    quantity, is_analyze, risk_based_quantity = sized

    rr = _log_entry_sizing(signal, quantity, sizing_capital, risk_based_quantity)
    order = _build_entry_order(signal, quantity, is_analyze)

    # Freshness again, immediately before the order (E-19): the check at dispatch ran before the
    # capital, margin and sizing reads, which can take longer than the limit. Entries only.
    if await _entry_stale_before_send(signal):
        return

    # Send to OpenAlgo (routes to live broker or sandbox automatically)
    sent_at = datetime.now(IST).replace(microsecond=0)  # broker order stamps are whole seconds
    trade_result = await send_order(order)
    if trade_result.status == OrderStatus.TIMEOUT:
        recovered = await _recover_ambiguous_entry_timeout(signal, order, sent_at)
        if recovered is not None:
            trade_result = recovered
    entry_row_id = None
    timeout_row_saved = False
    if trade_result.status == OrderStatus.SUCCESS:
        # Written the moment the broker accepted the order: a crash in the notice, the stop, the
        # fill lookup or the bad-fill guard below must still leave a row a restart can restore.
        entry_row_id = save(signal, order, trade_result)
    elif trade_result.status == OrderStatus.TIMEOUT:
        # The TIMEOUT row is written at once and carries the hold (context.timeout_hold), so a
        # restart or a day rollover cannot lose an unresolved entry.
        timeout_row_id = save(signal, order, trade_result)
        timeout_row_saved = True
        held = order_reconcile.get_uncertain(signal.strategy, signal.symbol)
        if held is not None and held.kind == "ENTRY" and held.row_id is None:
            _persist_entry_hold(held, timeout_row_id)
    await _notify_entry_outcome(signal, trade_result, rr)

    if trade_result.status == OrderStatus.SUCCESS:
        # Hand the reservation over to record_trade() with no await in between, so the slot
        # is never counted twice and never visible as free. _establish_position owns the entry
        # row from here (it saves one if the write above failed), so nothing is saved after it.
        risk_engine.release_entry(_entry_token(signal))
        await _establish_position(signal, order, quantity, trade_result, entry_row_id=entry_row_id)
        return

    if not timeout_row_saved:
        save(signal, order, trade_result)


async def _entry_halted(signal) -> bool:
    """True if the engine has stopped accepting NEW risk — see mode_guard.

    Two things set the halt, and both mean the same thing for an entry: the conditions this
    trade would be sized and managed under are no longer the ones the engine is configured
    for. A mid-session OpenAlgo mode flip (mode_guard.check_for_flip) leaves the risk
    profile, counter isolation and audit labels pointing at the wrong mode. A dead Telegram
    listener (startup._enter_degraded_mode) means no TP or EXIT alert can arrive either, so
    a new position would be one the engine has no way to be told to close.

    Runs FIRST, before the symbol and risk gates: nothing about a halted engine is worth
    evaluating further. EXIT signals never come through here — closing an open position must
    always stay possible.
    """
    from signal_engine.engine import mode_guard

    if not mode_guard.is_halted():
        return False
    reason = mode_guard.halt_reason()
    logger.critical(f"ENTRY REFUSED (engine halted), skipping {signal.symbol}: {reason}")
    await _decline(signal, stage="halted", reason=reason)
    return True


def _now_ist() -> datetime:
    """The wall clock for the time-exit entry gate (one seam so tests can set the time)."""
    return datetime.now(IST)


async def _entry_product_conflict(signal) -> bool:
    """True (entry declined, no order) when the signal names a product other than the strategy's.

    The strategy profile's product (else the global one) is the single source for the entry
    order, its stop, tracking, margin and cleanup. A signal that carries a different product
    (a Pine "Product:" line, a runner signal) is refused, never silently overridden. Otherwise
    the resolved product is stamped on the signal so every later step uses the same one.
    """
    configured = resolved_product(settings, signal.strategy)
    if isinstance(signal.product, str) and signal.product and signal.product != configured:
        reason = (
            f"product conflict: strategy={signal.strategy} symbol={signal.symbol} "
            f"configured_product={configured!r} signal_product={signal.product!r}"
        )
        logger.critical(f"ENTRY REFUSED, {reason}; no order sent")
        await _decline(signal, stage="product_conflict", reason=reason)
        return True
    signal.product = configured or None
    return False


async def _entry_after_time_exit(signal) -> bool:
    """True if a new intraday (MIS) entry arrives while or after the time exit runs.

    The time exit closes every MIS position at its configured time. A position opened after
    that moment would have no exit scheduled and would be left to the broker's own square-off,
    so the entry is declined. CNC entries are untouched (the time exit never closes them), and
    so is off-hours testing, which runs outside market hours by design. EXIT signals never come
    through here.
    """
    if not getattr(settings, "time_exit_enabled", False) or settings.allow_off_hours_testing:
        return False
    if (signal.product or resolved_product(settings, signal.strategy)) != "MIS":
        return False
    now = _now_ist()
    boundary = eod_time_for(settings, signal.strategy)  # the strategy's own EOD time
    if tracker._time_exit_active is not True and (now.hour, now.minute) < boundary:
        return False
    reason = (
        f"the {boundary[0]:02d}:{boundary[1]:02d} time exit has started or passed; "
        "a new intraday position would have no exit scheduled"
    )
    logger.warning(f"ENTRY REFUSED (after time exit), skipping {signal.symbol}: {reason}")
    await _decline(signal, stage="time_exit", reason=reason)
    return True


async def _entry_rejected_by_symbol_rules(signal) -> bool:
    """True if the symbol itself makes this entry impossible at the broker."""
    product = signal.product or resolved_product(settings, signal.strategy)
    if product != "MIS":
        return False

    # Reject T2T (BE series) symbols for MIS orders — broker will reject immediately.
    exchange = signal.exchange or settings.exchange
    if _is_be_series(signal.symbol, exchange):
        msg = f"{signal.symbol} is T2T (BE series) — MIS not allowed, add to blacklist to suppress"
        logger.warning(msg)
        await _decline(signal, stage="symbol_rules", reason=msg)
        return True

    # Pre-flight broker reject list — symbols the broker is known to refuse for MIS
    # (GSM, ASM stage IV, F&O ban list, stock-specific overrides). Avoids a wasted slot
    # and a guaranteed rejection round-trip. Maintained in config.yaml broker_restrictions.
    if signal.symbol.upper() in settings.broker_mis_rejected:
        msg = (
            f"{signal.symbol} is on broker MIS reject list (broker_restrictions.flattrade.mis_rejected) "
            "— skipping to avoid certain rejection"
        )
        logger.warning(msg)
        await _decline(signal, stage="symbol_rules", reason=msg)
        return True

    return False


async def _entry_rejected_by_trade_policy(signal) -> bool:
    """True if the strategy's trade policy (spec item 15) declines this entry.

    Applies to a strategy listed in `runner.strategies` that states an entry cap; a Pine strategy
    that is not listed there is untouched. The counters count FILLED entries and are rebuilt from the
    ledger and the tracker on every call, so a restart cannot reset them and no second copy of the
    state exists. An unreadable ledger declines the entry (a new entry is never taken on a count
    that could not be checked).
    """
    entry = settings.runner.strategies.get(signal.strategy.upper())
    if entry is None or entry.max_entries_per_direction_per_day is None:
        return False
    policy = trade_policy.TradePolicy(
        max_entries_per_direction_per_day=entry.max_entries_per_direction_per_day
    )
    today = datetime.now(IST).date()
    try:
        fills = fetch_entry_fill_directions(signal.strategy, signal.symbol)
    except Exception:
        logger.exception(f"trade policy: cannot read today's entries for {signal.strategy} {signal.symbol}")
        await _decline(signal, stage="trade_policy", reason="today's entries could not be read")
        return True
    held = tracker.find_position(signal.symbol, signal.strategy)
    open_direction = 0 if held is None else (1 if held.direction == Direction.LONG else -1)
    state = trade_policy.rebuild(today, fills, open_direction)
    direction = 1 if signal.direction == Direction.LONG else -1
    verdict = trade_policy.can_arm(policy, state, direction)
    if not verdict:
        return False
    reason = (
        f"{verdict}: {signal.direction.value} {signal.symbol} filled "
        f"{state.long_fills if direction == 1 else state.short_fills} of "
        f"{entry.max_entries_per_direction_per_day} today"
        if verdict == trade_policy.DIRECTION_ALREADY_TAKEN
        else f"{verdict}: {signal.symbol} already has a position"
    )
    logger.warning(f"Trade policy declined {signal.strategy} entry: {reason}")
    await _decline(signal, stage="trade_policy", reason=reason)
    return True


async def _entry_passes_risk_gates(signal) -> bool:
    """Exposure, symbol-concentration and sector-concentration limits."""
    if not risk_engine.check_exposure(signal.strategy):
        reason = risk_engine.exposure_block_reason(signal.strategy)
        logger.warning(f"Risk limit reached, skipping {signal.symbol}: {reason}")
        await _decline(signal, stage="risk_gates", reason=reason)
        return False

    if tracker.find_position(signal.symbol, signal.strategy) is not None:
        # The tracker holds one position per strategy and symbol: a second entry would replace
        # the first, whose stop the duplicate-stop cleanup then cancels (BEL 2026-10-28).
        logger.warning(f"{signal.strategy} already holds a tracked {signal.symbol} position, skipping")
        await _decline(signal, stage="risk_gates", reason="symbol already held by this strategy")
        return False

    if not risk_engine.can_trade_symbol(signal.symbol, signal.strategy):
        logger.warning(f"Symbol concentration limit reached for {signal.symbol}")
        await _decline(signal, stage="risk_gates", reason="symbol concentration limit")
        return False

    if not risk_engine.can_trade_sector(signal.symbol, signal.strategy):
        logger.warning(f"Sector concentration limit reached for {signal.symbol}")
        await _decline(signal, stage="risk_gates", reason="sector concentration limit")
        return False

    per_direction = _max_open_per_direction(signal.strategy)
    if per_direction is not None:
        taken = len(_same_direction_symbols(signal.strategy, signal.direction))
        if taken >= per_direction:
            reason = (
                f"same-direction position limit reached: {taken} of {per_direction} "
                f"{signal.direction.value} positions already open or being entered"
            )
            logger.warning(f"{signal.strategy} entry for {signal.symbol} declined: {reason}")
            await _decline(signal, stage="risk_gates", reason=reason)
            return False

    # No await since the checks above: take the slot now so a concurrent entry sees it.
    risk_engine.reserve_entry(_entry_token(signal), signal.strategy, signal.symbol)
    _claim_direction_slot(_entry_token(signal), signal)
    return True


async def _resolve_entry_capital(signal) -> float | None:
    """Fetch live capital from OpenAlgo. Returns None if the entry cannot be funded."""
    capital = await fetch_available_capital()
    if capital <= 0:
        logger.error("Cannot fetch capital from OpenAlgo, skipping trade")
        await _decline(signal, stage="capital", reason="capital fetch failed or zero")
        return None

    # Minimum capital floor — skip entry if live capital is too depleted.
    # When existing positions consume most of the margin, the margin floor scales qty
    # down to tiny sizes (8-12 shares) that get broker-rejected anyway. Blocking here
    # prevents wasted API calls, avoids consuming the trades_per_day counter, and
    # keeps the remaining capital free for SL exits on open positions.
    if settings.min_capital_for_entry > 0 and capital < settings.min_capital_for_entry:
        msg = (
            f"Insufficient capital for new entry: live={capital:,.0f} < "
            f"min={settings.min_capital_for_entry:,.0f} INR"
        )
        logger.warning(msg)
        await _decline(signal, stage="capital", reason=msg)
        return None

    return capital


async def _resolve_entry_quantity(
    signal, capital: float, sizing_capital: float
) -> "tuple[int, bool] | None":
    """Size the position and fit it to broker margin.

    Returns (quantity, is_analyze, risk_based_quantity) or None if the trade cannot be
    taken. risk_based_quantity is the pre-margin figure, kept so the sizing log can say when
    the two differ — see _log_entry_sizing().
    """
    quantity = risk_engine.calculate_quantity(signal, capital=sizing_capital)
    risk_based_quantity = quantity
    if quantity <= 0:
        msg = (
            f"Sizing returned 0 for {signal.symbol}: {risk_engine.zero_quantity_reason(signal)} "
            f"(capital={sizing_capital:,.0f})"
        )
        logger.info(msg)
        await _decline(signal, stage="sizing", reason=msg)
        return None

    # Adjust qty to fit actual broker margin (uses live capital, not day-start)
    # Skip in analyze mode: sandbox has fixed virtual capital, broker margin API is not available
    _, is_analyze = await fetch_trading_mode(entry_mode_max_age())
    if is_analyze:
        if not await _sandbox_can_fund(signal, quantity):
            return None
        logger.info(
            f"Analyze mode: skipping margin check for {signal.symbol}, using risk-based qty={quantity}"
        )
    else:
        try:
            quantity = await adjust_qty_for_margin(signal, quantity, capital)
        except MarginAPIError as e:
            msg = f"Margin API failed: {e}"
            logger.error(f"{signal.symbol}: {msg}, skipping trade")
            await _decline(signal, stage="margin", reason=msg)
            return None
        if quantity <= 0:
            msg = (
                f"Insufficient capital after margin check - {signal.symbol} requires more "
                f"margin than available (capital={capital:,.0f}, risk-based qty="
                f"{risk_based_quantity}, mis_margin_pct={settings.mis_margin_pct:.0%})"
            )
            logger.warning(msg)
            await _decline(signal, stage="margin", reason=msg)
            return None

    # Apply test qty cap if configured (for minimal exposure live testing)
    if settings.test_qty_cap > 0 and quantity > settings.test_qty_cap:
        logger.info(f"Test qty cap: {quantity} -> {settings.test_qty_cap} for {signal.symbol}")
        quantity = settings.test_qty_cap

    return quantity, is_analyze, risk_based_quantity


def _max_leverage() -> float:
    """Broker-funded leverage ceiling from broker.mis_margin_pct, or 0.0 for "unknown".

    Defensive about the value: this is only used to decide whether to ADD a warning to a log
    line, so a missing or non-numeric setting must degrade to "say nothing" rather than
    raise inside the entry path.
    """
    try:
        margin_pct = float(settings.mis_margin_pct)
    except (TypeError, ValueError):
        return 0.0
    return 1 / margin_pct if margin_pct > 0 else 0.0


def _effective_sizing_risk() -> tuple[float, str]:
    """(risk_per_trade fraction, trade mode) that RiskEngine actually sizes with.

    Logging-only helper. Falls back to the global setting only if the engine attribute is
    missing, so the sizing line can never raise inside the entry path.
    """
    risk_pct = getattr(risk_engine, "risk_per_trade", None)
    if not _is_number(risk_pct):
        risk_pct = settings.risk_per_trade
    return float(risk_pct), str(getattr(risk_engine, "_trade_mode", "unknown"))


def _log_entry_sizing(
    signal, quantity: int, sizing_capital: float, risk_based_quantity: int = 0
) -> float:
    """Emit the one-line sizing audit trail. Returns the reward:risk ratio.

    `risk_based_quantity` is the qty BEFORE adjust_qty_for_margin() scaled it to fit live
    capital. When the two differ the line says so, because the difference silently changes
    what a trade actually risks: the R-multiple stays comparable (it is per-share) but the
    rupee P&L, and therefore every loss-limit counter, stops corresponding to "N full stops"
    — which is the mental model those limits are written in. Defaults to `quantity` for
    callers that never scaled.

    The line also carries implied leverage. Under fixed_fractional the notional is
    risk_per_trade / (sl_pct x (1 + slippage)) and the ENTRY PRICE CANCELS OUT, so at the
    0.20% min_sl_pct BREAKOUT/EMA9/BREAKINGTRADE use it is 4.55x regardless of the stock —
    and at 20% MIS margin one such position needs ~91% of a Rs 35k account. Derivable, but
    nobody derives it mid-session, so it goes in the line and is warned about when the broker
    could not fund it.
    """
    risk_per_share = abs(signal.entry - signal.sl)
    # The EFFECTIVE risk fraction is the one RiskEngine sized with: mode_profiles.<mode>
    # may override sizing.risk_per_trade (runtime.apply_trade_mode), so the global setting
    # can differ from what was actually used. Log what sizing used, never the global.
    risk_pct, trade_mode = _effective_sizing_risk()
    risk_amount = sizing_capital * risk_pct
    # Effective SL used for sizing — may be capped if max_sl_pct_for_sizing is set
    effective_sl = risk_per_share
    if settings.max_sl_pct_for_sizing > 0 and signal.entry > 0:
        max_sl_dist = signal.entry * settings.max_sl_pct_for_sizing
        if risk_per_share > max_sl_dist:
            effective_sl = max_sl_dist
    adjusted_rps = effective_sl * (1 + settings.slippage_factor)
    # tp 0 = no take-profit (trailing-stop strategies): no reward figure to report
    reward_per_share = abs(signal.tp - signal.entry) if signal.tp > 0 else 0.0
    rr = reward_per_share / risk_per_share if risk_per_share > 0 else 0
    pos_value = quantity * signal.entry
    risk_total = quantity * risk_per_share
    cap_note = (
        f" [SL capped {risk_per_share:.2f}->{effective_sl:.2f} for sizing]"
        if effective_sl < risk_per_share
        else ""
    )
    # Margin scaling drift (T1) — only mentioned when it actually happened.
    risk_based_quantity = risk_based_quantity or quantity
    scale_note = (
        f" [margin-scaled {risk_based_quantity} -> {quantity}, "
        f"actual risk {risk_total / sizing_capital:.2%} vs intended "
        f"{risk_pct:.2%}]"
        if risk_based_quantity != quantity
        else ""
    )

    # Implied leverage, and whether the product's margin can fund it at all.
    leverage = pos_value / sizing_capital if sizing_capital > 0 else 0.0
    max_leverage = _max_leverage()
    lev_note = ""
    if max_leverage and leverage > max_leverage:
        lev_note = (
            f" WARNING: notional {pos_value:,.0f} is {leverage:.1f}x capital and exceeds "
            f"the {max_leverage:.0f}x allowance at mis_margin_pct={1 / max_leverage:.0%}"
            " - the margin API will cut this order"
        )

    logger.info(
        f"Sizing [{signal.symbol}]: mode={trade_mode} capital={sizing_capital:,.0f} "
        f"risk={risk_pct:.2%}={risk_amount:,.0f} "
        f"entry={signal.entry} sl={signal.sl} tp={signal.tp} "
        f"risk/sh={risk_per_share:.2f}(+{settings.slippage_factor:.0%}slip={adjusted_rps:.2f}){cap_note} "
        f"reward/sh={reward_per_share:.2f} R:R=1:{rr:.1f} "
        f"qty=floor({risk_amount:,.0f}/{adjusted_rps:.2f})={quantity} "
        f"value={pos_value:,.0f} leverage={leverage:.1f}x "
        f"total_risk={risk_total:,.0f}({risk_total / sizing_capital:.2%})"
        f"{scale_note}{lev_note}"
    )
    return rr


def _is_number(value) -> bool:
    """True for a real numeric reading. Excludes bool (True would pass as 1) and any
    stand-in object that merely defines __float__."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


async def _sandbox_can_fund(signal, quantity: int) -> bool:
    """False (and a DECLINED row) when the sandbox plainly cannot fund this order.

    Analyze mode skips the Margin API - the sandbox has no broker to ask - and sizes off the
    fixed sizing.sandbox_capital pool, so nothing in the entry path knew what the sandbox
    actually had left. On 2026-09-11 that meant 14 of 26 validated signals were sent and
    bounced with "Insufficient funds", each landing in trades.db as a broker REJECTION.

    The distinction matters for the paper experiment, not just for tidiness. config.yaml's
    analyze profile removed max_open_positions specifically so a decline would say something
    about the STRATEGY; a drained sandbox put a capacity cap back silently, and labelled its
    refusals as broker errors. Declining here records the real reason and leaves the sizing
    model (equal risk off a fixed pool) untouched.

    An unreadable balance is NOT a refusal - see fetch_funds_available().
    """
    available = await fetch_funds_available()
    # getattr: the gate must degrade to "unknown, allow" on any missing config rather than
    # raising inside the entry path - see _is_number() below.
    margin_pct = getattr(settings, "mis_margin_pct", None)
    sizing_pool = getattr(settings, "sandbox_capital", None)

    # isinstance, not float(): "unknown" must not be mistaken for a real balance. A
    # transient funds-API blip (or a missing config value) must not throw away signals for a
    # reason that has nothing to do with the sandbox being empty - and float() would happily
    # coerce a stand-in object into a plausible-looking number.
    if not all(_is_number(v) for v in (available, margin_pct, sizing_pool)):
        return True

    required = quantity * signal.entry * margin_pct
    if required <= available:
        return True

    msg = (
        f"Sandbox cannot fund this order: needs ~{required:,.0f} INR margin "
        f"({quantity} x {float(signal.entry):,.2f} x {margin_pct:.0%}) but the sandbox has "
        f"{available:,.2f} INR left. Sizing still uses the {sizing_pool:,.0f} sandbox_capital "
        "pool, so this is a CAPACITY limit, not a signal-quality one - top the sandbox up to "
        "keep the paper sample complete."
    )
    logger.warning(f"{signal.symbol}: {msg}")
    await _decline(signal, stage="sandbox_margin", reason=msg)
    return False


def _build_entry_order(signal, quantity: int, is_analyze: bool):
    """Build the entry order, applying the analyze-mode off-hours product override.

    In analyze mode with off-hours testing enabled, override MIS→CNC to bypass the
    sandbox after-hours restriction (sandbox blocks new MIS orders outside the
    09:00–squareoff window).
    """
    product = signal.product or resolved_product(settings, signal.strategy)
    off_hours_product_override = (
        is_analyze
        and settings.allow_off_hours_testing
        and product == "MIS"
    )
    if off_hours_product_override:
        logger.info(f"Off-hours testing: overriding product MIS→CNC for {signal.symbol}")
        product = "CNC"
    # The product really sent is the one the position is tracked, stopped and cleaned up under.
    signal.product = product
    return build_order(signal, quantity, product=product)


async def _recover_ambiguous_entry_timeout(
    signal, order, sent_at: datetime | None = None
) -> "TradeResult | None":
    """Check whether an entry order that TIMED OUT/ERRORed client-side actually filled.

    send_order's TIMEOUT/ERROR only means the HTTP response never arrived in time — not
    that OpenAlgo/the broker never processed the order. 2026-09-24: NAUKRI and SOLARINDS
    both timed out on entry, yet their orders showed status=complete on the broker's own
    orderbook ~6-9s later. _handle_entry treated the timeout as "no position" and never
    called _establish_position — so both fills sat on the broker completely untracked: no
    SL, no TP monitoring, no risk-slot accounting, invisible to the engine and to the
    trader. Poll the orderbook for a completed order matching this signal before
    conceding the entry genuinely never happened.

    Matches on symbol + action + quantity + order_status=complete, skipping order ids this
    engine already booked today or tracks, and rows tagged for another strategy. The triple
    alone is NOT unique: a same-day re-entry at the same size (ADANIPORTS 10:50 then 11:20,
    2026-10-01) matches the earlier, closed fill. The order's own stamp must also be readable
    and at or after the send (sandbox and Flattrade formats); an unreadable or borderline stamp
    holds the entry as unconfirmed instead of adopting it.
    """
    action = order.action.value
    # Orders already booked today for this symbol (an earlier entry that has since closed
    # and left the tracker). ADANIPORTS 2026-10-01: the 11:20 re-entry timed out and the
    # 10:50 entry (same symbol, side and quantity) was adopted in its place.
    booked_ids = fetch_order_ids_today(signal.symbol)
    since = sent_at or datetime.now(IST).replace(microsecond=0)
    last_read_clean = False
    last_evidence = "order book unreadable"
    for attempt in range(1, settings.entry_timeout_recovery_attempts + 1):
        await asyncio.sleep(settings.entry_timeout_recovery_delay_seconds)
        orderbook = await fetch_orderbook()
        if orderbook is None:
            last_read_clean = False
            continue
        # Only a DEFINITE copy (readable stamp at or after the send) identifies this entry. A copy
        # whose stamp is unreadable or a few seconds before the send is AMBIGUOUS: it may be an
        # earlier untracked fill of the same size, so it is held, never adopted (owner rule
        # 2026-10-26). Ids already booked today or tracked under another signal are not copies.
        tracked = {p.entry_order_id for p in tracker._positions.values() if p.entry_order_id}
        match = order_reconcile.classify_book_detail(
            orderbook, signal.symbol, action, order.quantity, since,
            strategy=signal.strategy, exclude=frozenset(booked_ids) | tracked,
        )
        if match.partial or match.complete:
            # A fill is real exposure, but it is NOT adopted (no unique order identifier exists):
            # the hold stays and the matching rows are reported as evidence for the operator.
            state = order_reconcile.PARTIAL_UNRESOLVED if match.partial else order_reconcile.UNRESOLVED
            return await _hold_uncertain_entry(
                signal, order, since, state=state, evidence=_match_evidence(match)
            )
        if order_reconcile.release_proof(match):
            # BUG-084: dead rows with zero fill are EVIDENCE only. There is no unique order id,
            # so the rows cannot be proven to be this order: the hold stays until the operator
            # confirms through --resolve-entry. Never an automatic release.
            return await _hold_uncertain_entry(
                signal, order, since,
                evidence=_match_evidence(match) + _DEAD_ZERO_NOTE,
            )
        if match.ambiguous:
            logger.critical(
                f"Entry order timeout for {signal.symbol} [{signal.strategy}]: ambiguous broker "
                f"copies {', '.join(match.ambiguous)} can neither be adopted nor ruled out"
            )
        # Still working, ambiguous, or a dead row whose fill cannot be read: not a clean "no".
        last_read_clean = not (match.working or match.ambiguous or match.dead_unknown)
        last_evidence = _match_evidence(match)
    if not last_read_clean:
        return await _hold_uncertain_entry(signal, order, since, evidence=last_evidence)
    # A clean read right after a timeout is not proof the order never lands: NTPC, AXISBANK and
    # KOTAKBANK 2026-10-15 filled seconds after the checks above and sat unprotected for an hour.
    # Watch the entry for a bounded window (state WATCHED); afterwards it becomes UNRESOLVED with
    # no deadline: an empty book never releases it, and a late fill is reported, never adopted.
    _begin_entry_hold(
        signal, order, since, state=order_reconcile.WATCHED,
        watch_until=datetime.now(IST) + timedelta(seconds=_LATE_FILL_WATCH_SECONDS),
        evidence="order book empty after timeout",
    )
    logger.warning(
        f"Entry timeout recovery for {signal.symbol}: no matching completed order after "
        f"{settings.entry_timeout_recovery_attempts} clean checks - not a confirmed failure; watching for a "
        f"late fill for {_LATE_FILL_WATCH_SECONDS:.0f}s and holding new entries for this symbol"
    )
    return None


#: Appended to the evidence when the book shows only dead rows with a readable zero fill. It is a
#: report, never a release (BUG-084): the operator decides through --resolve-entry.
_DEAD_ZERO_NOTE = "; candidates dead with zero fill: operator may confirm via --resolve-entry"


def _match_evidence(match) -> str:
    """One-line description of what the order book showed (ids and counts only)."""
    parts = []
    for label, ids in (
        ("complete", match.complete), ("partial_fill", match.partial),
        ("ambiguous", match.ambiguous), ("dead_unreadable_fill", match.dead_unknown),
        ("dead_zero", match.dead_zero), ("dead_zero_ambiguous", match.dead_zero_ambiguous),
        ("identified", match.identified),
    ):
        if ids:
            parts.append(f"{label}={list(ids)}")
    if match.working:
        parts.append(f"working={match.working}")
    return ", ".join(parts) or "no matching row"


#: How long a timed-out entry that a clean read could not find stays watched for a late fill.
#: A policy candidate: the 2026-10-15 server stalls ran up to ~50s.
_LATE_FILL_WATCH_SECONDS = 120.0
#: How long, after an exit is resent, the timed-out original is still watched for (see
#: _watch_for_late_duplicate): the server can take ~6 minutes on a sandbox MARKET order.
_LATE_DUPLICATE_WATCH_SECONDS = 600.0
#: How often a timed-out EXIT's late-fill watch re-reads the order book (the server is already slow).
_EXIT_WATCH_POLL_SECONDS = 5.0


async def _hold_uncertain_entry(
    signal, order, since: datetime, *, state: str = order_reconcile.UNRESOLVED, evidence: str = ""
) -> TradeResult:
    """The entry's fate is unknown (book unreadable, order still working, or a fill that is not
    adopted): block new orders for this instrument until the operator reconciles it, and alert.

    KALYANKJIL 2026-10-13: a timed-out BUY 188 filled on the broker and nothing tracked it.
    """
    _begin_entry_hold(signal, order, since, state=state, evidence=evidence or "order book unreadable")
    # State what the book evidence actually says (complete / partial / working / ambiguous / none):
    # 2026-12-30 this line claimed the book had no answer while the hold evidence held a completed order.
    verdict = orphan_watch.evidence_verdict(evidence or "order book unreadable")
    message = (
        f"UNCERTAIN: {order.action.value} {order.quantity} {signal.symbol} [{signal.strategy}] "
        f"entry was sent but its outcome is unknown; {orphan_watch.evidence_sentence(verdict)} "
        f"(evidence={verdict}); no further orders for this symbol until it is reconciled"
    )
    logger.critical(f"ENTRY {message}. The order may be live at the broker with no stop: check now.")
    return TradeResult(status=OrderStatus.TIMEOUT, message=message)


async def _entry_held_by_unresolved_order(signal) -> bool:
    """True when an earlier order on this instrument (or by this strategy) is still unconfirmed.

    An unresolved ENTRY hold blocks every strategy's NEW entry on the same (exchange, symbol):
    the broker net position is shared, so one strategy's unowned fill is every strategy's
    unknown. Exits of tracked positions never come through here. An unresolved EXIT is
    reconciled first, as before; a completed exit is alerted and the tracker poll books it.
    """
    exchange = str(getattr(signal, "exchange", "") or getattr(settings, "exchange", "") or "")
    holder = order_reconcile.instrument_holder(signal.symbol, exchange)
    own = order_reconcile.get_uncertain(signal.strategy, signal.symbol)
    if holder is None and own is not None and own.kind == "ENTRY":
        holder = own  # an entry hold recorded without an exchange still blocks its own strategy
    if holder is not None:
        reason = (
            f"unresolved entry hold on {signal.symbol} exchange={exchange} held by strategy "
            f"{holder.strategy} (state {holder.state}, row {holder.row_id}); reconcile it first"
        )
        logger.warning(f"ENTRY REFUSED for {signal.symbol} [{signal.strategy}]: {reason}")
        await _decline(signal, stage="unresolved_entry_hold", reason=reason)
        return True
    pending = own
    if pending is None:
        return False
    result = await order_reconcile.reconcile_timed_out_order(
        symbol=pending.symbol, action=pending.action, quantity=pending.quantity,
        since=pending.since, fetch_orderbook=fetch_orderbook,
        attempts=settings.entry_timeout_recovery_attempts,
        delay=settings.entry_timeout_recovery_delay_seconds,
        strategy=pending.strategy,
        exclude=_booked_ids_today(pending.symbol),
    )
    if order_reconcile.get_uncertain(signal.strategy, signal.symbol) is not pending:
        # The sweep settled this hold during the book read; a new entry waits.
        reason = (
            "an earlier order for this stock was settled while this entry was checking it; "
            "entry declined to avoid potentially doubling the position"
        )
        logger.warning(
            f"Entry for {signal.symbol} [{signal.strategy}] declined: an earlier order for this "
            "stock was settled while this entry was checking it, and a second entry could "
            "double the position. Check the position."
        )
        await _decline(signal, stage="unconfirmed_order", reason=reason)
        return True
    if result.outcome == order_reconcile.UNCERTAIN:
        logger.critical(
            f"ENTRY blocked for {signal.symbol} [{signal.strategy}]: an earlier {pending.kind} "
            f"order is still unconfirmed ({result.detail})"
        )
        return True
    _clear_unresolved(signal.strategy, signal.symbol)
    if result.outcome == order_reconcile.FILLED:
        await _adopt_untracked_entry(pending, result.order_id)
        return True  # the symbol now holds a position for this strategy: no second entry
    return False


async def _adopt_untracked_entry(pending, order_id: str) -> None:
    """DISABLED (order_reconcile.LATE_ADOPTION_ENABLED = False): a late fill is reported, never adopted.

    No unique order identifier exists today, so a same-size completed row is not proof of
    ownership. The matching order is logged as evidence and the operator reconciles it. A future
    enabled path must go through _entry_after_time_exit and the stop-through-market check and
    size the position from the FILLED quantity, not the ordered one.
    """
    if not order_reconcile.LATE_ADOPTION_ENABLED:
        logger.critical(
            f"UNADOPTED FILL {pending.action} {pending.quantity} {pending.symbol} [{pending.strategy}] "
            f"order {order_id}: adoption is disabled; the fill has no stop and is not tracked. "
            "Check the broker and protect or close it by hand."
        )
        return
    await _adopt_untracked_entry_enabled(pending, order_id)


async def _adopt_untracked_entry_enabled(pending, order_id: str) -> None:
    """An entry that timed out was found filled at the broker: track it and place its stop.

    Runs the same establishment path as a normal entry, so the signal's stop goes in, the fill is
    priced, and the bad-fill guard closes it at once if it slipped past the entry limits.
    KALYANKJIL 2026-10-13 sat on the broker 49 minutes with no stop because nothing did this.
    """
    signal, order = pending.signal, pending.order
    if signal is None or order is None:
        logger.critical(
            f"UNTRACKED FILL {pending.action} {pending.quantity} {pending.symbol} "
            f"[{pending.strategy}] order {order_id}: no signal kept, cannot place a stop. Close it or "
            "protect it at the broker now."
        )
        return
    trade_result = TradeResult(order_id=order_id, status=OrderStatus.SUCCESS, message="recovered after timeout")
    logger.critical(
        f"ENTRY {pending.symbol} [{pending.strategy}] order {order_id} completed after a timeout: "
        "adopting it and placing its stop"
    )
    # The caller released the watch claim with no await before this line; this claim takes over
    # until the position is registered, so the same-direction cap never sees the fill as gone.
    adopt_token = f"adopt:{pending.strategy}:{pending.symbol}"
    _claim_direction_slot(adopt_token, signal)
    try:
        await _establish_position(signal, order, order.quantity, trade_result)  # saves the entry
    except Exception:  # noqa: BLE001 - alert instead of losing the position silently
        logger.exception(
            f"UNTRACKED FILL: adopting {pending.symbol} [{pending.strategy}] order {order_id} failed. "
            "It has no stop: check the broker now."
        )
        return
    finally:
        _release_direction_slot(adopt_token)
    logger.info(
        f"ENTRY ADOPTED: {pending.symbol} [{pending.strategy}] order {order_id} filled after a timeout "
        "and is now tracked with its stop."
    )


_SWEEP_INTERVAL_SECONDS = 30.0
_UNRESOLVED_ALERT_SECONDS = 600.0


async def _apply_late_partial_exit(pos, pending, order_id: str = "") -> None:
    """A held PARTIAL exit was found filled: track the remaining shares and let the poll re-stop.

    Its order id is not the order that closes the position, so it is not filed as the stop id
    (the poll would skip the stop retry, and a later empty book would book the whole position
    closed). The quantity is reduced, the dead stop id and its retry counters are cleared so
    the poll's missing-stop retry places a stop for the remaining shares, and the late fill is
    logged once. The leg's P&L is booked from the order's own fill price, exactly as an on-time
    partial exit is. When that price cannot be read, nothing is booked and the log line says so.
    """
    exit_qty = pending.quantity
    base_price = pos.fill_price or pos.entry_price
    fill_price = await fetch_order_fill_price(order_id, pos.strategy) if order_id else None
    leg = None
    if fill_price and base_price:
        leg = leg_pnl(pos.direction, base_price, fill_price, exit_qty)
    remaining = pos.quantity - exit_qty
    pos.quantity = remaining
    pos.sl_order_id = ""
    pos.sl_retry_count = 0
    pos.last_sl_retry_at = None
    # The poll re-places the stop from pos.sl: for a multi-TP TP1 leg that must be the runner
    # stop the on-time path would have set, not the original SL (DELHIVERY, SRF 2026-12-31).
    runner_stop_set = False
    if (pending.tp_level or "").upper() == "TP1" and multi_tp_active(settings, pos.strategy, pos.direction):
        # Label the leg as the on-time path does (once), so the final close is not left
        # reading TIME alone. exit_types is label-only: no P&L or counter reads it for this.
        if "TP1" not in pos.exit_types:
            pos.exit_types.append("TP1")
        target = _runner_sl_target(pos, pending.tp_level)
        if target is not None:
            pos.sl = target[0]
            runner_stop_set = True
            logger.warning(
                f"Runner SL for {pos.symbol}: late TP1 exit, stop moved to {target[1]} "
                f"{target[0]:.2f} for the re-placed stop [{pos.strategy}]"
            )
    if leg is not None:
        _, current_realised = await _book_realised_pnl_delta()
        pos.realized_pnl += leg
        tracker.record_exit(pnl=leg, is_partial=True, new_realised_pnl=current_realised)
        risk_engine.record_partial_close(leg, strategy=pos.strategy)
    if runner_stop_set:
        # The on-time TP1 leg's row carries sl_after, which a restart reads to put the runner
        # stop back; without this row it would recover the original SL.
        save_late_partial_leg(
            strategy=pos.strategy, symbol=pos.symbol, entry=pos.entry_price, sl=pos.sl, tp=pos.tp,
            quantity=exit_qty, order_id=order_id, exit_price=fill_price, pnl=leg or 0.0,
            exit_type=(pending.tp_level or "TP1").upper(), sl_after=pos.sl,
            sig_id=getattr(pos, "sig_id", None) or None, pnl_known=leg is not None,
        )
    logger.critical(
        f"EXIT {pos.symbol} [{pos.strategy}]: a partial exit of {exit_qty} completed late; "
        f"tracking {remaining} remaining, the poll re-places the stop"
        + (f"; leg P&L {leg:,.2f} booked" if leg is not None else "; leg P&L not booked (no fill price)")
    )


def _hold_taken_over(pending) -> bool:
    """True when another path has settled `pending`, or is settling it now.

    An exit hold whose leg's exit lock is held is being settled by a signal path: it reads the
    book itself and decides, so the sweep leaves the hold untouched and looks again next cycle.
    Synchronous on purpose: nothing may run between this check and the sweep's decision.
    """
    if order_reconcile.get_uncertain(pending.strategy, pending.symbol) is not pending:
        return True
    if pending.kind == "ENTRY":
        return False
    lock = _exit_locks.get(_exit_lock_key(pending.symbol, pending.strategy))
    return lock is not None and lock.locked()


async def sweep_unresolved_orders(entry_only: bool = False) -> None:
    """Resolve timed-out orders left UNCERTAIN, from the tracker poll once the broker answers.

    entry_only (the zero-position poll): only the entry-hold sweep runs; no exit hold is
    touched and no late-duplicate handling runs, so nothing here can close or cancel an order.

    Without this a held order waits for the next signal on its symbol, and a position whose stop
    was cancelled for an exit that never confirmed stays naked in between. Stop protection is
    restored only on proof: an exit the order book shows absent (position still open, the stop
    confirmed not working); an entry found filled is adopted with its stop.
    """
    now = datetime.now(IST)
    for pending in order_reconcile.all_uncertain():
        if pending.kind == "ENTRY":
            await _sweep_entry_hold(pending, now)
            continue
        if entry_only:
            continue
        if pending.since.date() != now.date():
            logger.critical(
                f"Unresolved {pending.kind} order for {pending.symbol} [{pending.strategy}] is from "
                f"{pending.since.date()}: dropping the hold, verify the broker position by hand"
            )
            _clear_unresolved(pending.strategy, pending.symbol)
            continue
        if not order_reconcile.due(pending, now, _SWEEP_INTERVAL_SECONDS):
            continue
        result = await order_reconcile.reconcile_timed_out_order(
            symbol=pending.symbol, action=pending.action, quantity=pending.quantity,
            since=pending.since, fetch_orderbook=fetch_orderbook, attempts=1, delay=0.0,
            strategy=pending.strategy,
            exclude=_booked_ids_today(pending.symbol),
        )
        if _hold_taken_over(pending):
            continue  # another path settles this hold: it acts once, not twice
        if result.outcome == order_reconcile.UNCERTAIN:
            if order_reconcile.alert_due(pending, now, _UNRESOLVED_ALERT_SECONDS):
                logger.critical(
                    f"{pending.kind} order for {pending.symbol} [{pending.strategy}] still unconfirmed "
                    f"({result.detail}). Check the broker."
                )
            continue
        if result.outcome == order_reconcile.ABSENT and order_reconcile.watch_open(pending, now):
            continue  # still inside the late-fill watch: keep looking, never resend or re-protect
        decision = ""
        if pending.kind != "ENTRY" and result.outcome == order_reconcile.ABSENT:
            # The exit is proven absent; the stop comes back only on the broker's own proof that
            # the tracked position is still open in full (same side, same size).
            decision = await _absent_exit_decision(pending, now)
            if _hold_taken_over(pending):
                continue  # another path took the hold while the broker position was read
            if decision == "hold":
                continue
        _clear_unresolved(pending.strategy, pending.symbol)
        # (ENTRY holds never reach here: _sweep_entry_hold owns them; no entry is adopted or
        # released by an empty book.)
        pos = tracker.find_position(pending.symbol, pending.strategy)
        if result.outcome == order_reconcile.FILLED:
            logger.critical(
                f"EXIT {pending.symbol} [{pending.strategy}] order {result.order_id} completed at the broker; "
                "the tracker poll books the close"
            )
            partial = pos is not None and pending.quantity < pos.quantity
            if pos is not None and result.order_id and not partial:
                # book_close() writes pos.sl_order_id as the closing order: without this the close
                # is booked under the stop cancelled before the exit (4 days running, 10-27..10-30).
                # A PARTIAL exit's id is never the order that closes the position (see below).
                pos.sl_order_id = result.order_id
                # Record only (BUG-041): the marker tells the poll's close label that the id in
                # sl_order_id is an exit, not a filled stop. exit_order_id keeps the EXIT row id.
                pos.exit_order_id = result.order_id
                pos.sweep_booked_exit = True
            if result.duplicate_ids:
                await _handle_duplicate_exit_fills(pos, pending.action, pending.quantity, result)
            if partial:
                await _apply_late_partial_exit(pos, pending, result.order_id)
            continue
        if pos is not None:
            pos.claimed_exit = ""  # the exit never reached the broker: the close is not its own
        if decision == "flat":
            logger.critical(
                f"EXIT {pending.symbol} [{pending.strategy}] is not on the broker yet the position is "
                "flat there: hold released, no stop placed; the tracker poll books the close"
            )
            continue
        await _restore_stop_after_absent_exit(pending)
    if not entry_only:
        await _sweep_late_duplicates(now)
    _report_entry_holds_aggregate(now)


def _release_entry_hold(pending, *, by: str, evidence: str, remove_registry: bool) -> None:
    """Release an entry hold: slot, direction claim, instrument block and (optionally) registry.

    The registry key goes only when nothing else owns it: another hold on the same instrument
    or a broker row the startup reconcile put there keeps it.
    """
    _clear_unresolved(pending.strategy, pending.symbol)
    key = unresolved_identity_key(pending.symbol, pending.exchange)
    shared = key in UNRESOLVED_STARTUP_KEYS or key in _executor.UNRESOLVED_MANUAL_KEYS or any(
        unresolved_identity_key(h.symbol, h.exchange) == key for h in order_reconcile.entry_holds()
    )
    cleared = remove_registry and not shared
    if cleared:
        UNRESOLVED_BROKER_IDENTITIES.discard(key)
    logger.critical(
        f"ENTRY HOLD RELEASED ({by}): strategy={pending.strategy} symbol={pending.symbol} "
        f"exchange={pending.exchange} row_id={pending.row_id} registry_cleared={cleared} "
        f"evidence={evidence}"
    )


def _apply_hold_resolution(pending, resolution: dict) -> None:
    """The operator recorded a reconciliation in the row: release the slot, keep manual exposure."""
    try:
        filled = int(resolution.get("filled_qty", -1))
    except (TypeError, ValueError):
        if order_reconcile.alert_due(pending, datetime.now(IST), _UNRESOLVED_ALERT_SECONDS):
            logger.critical(
                f"ENTRY HOLD {pending.symbol} [{pending.strategy}] row {pending.row_id}: stored resolution "
                f"is malformed ({resolution!r}); hold kept, fix the row or resolve it again"
            )
        return
    dead = str(resolution.get("status", "")).lower() in order_reconcile._DEAD
    evidence = (
        f"operator={resolution.get('operator')} at={resolution.get('at')} "
        f"order_id={resolution.get('order_id')} status={resolution.get('status')} "
        f"filled_qty={filled} note={resolution.get('note')!r}"
    )
    if filled == 0 and dead:
        _release_entry_hold(pending, by="operator", evidence=evidence, remove_registry=True)
        return
    # A confirmed fill is manual / unattributed exposure: the entry reservation is released, the
    # (exchange, symbol) stays in the unresolved registry, and nothing is adopted.
    _executor.UNRESOLVED_MANUAL_KEYS.add(unresolved_identity_key(pending.symbol, pending.exchange))
    _release_entry_hold(pending, by="operator", evidence=evidence, remove_registry=False)
    logger.critical(
        f"MANUAL EXPOSURE {pending.symbol} exchange={pending.exchange} filled_qty={filled} "
        f"[{pending.strategy}]: not tracked, no stop, kept in the unresolved registry until a "
        "startup positionbook shows it flat. The engine will NOT close it and the time exit skips "
        f"it. Close it by hand: {orphan_watch.close_side(pending.action)} {filled} {pending.symbol} "
        f"exchange={pending.exchange} product={pending.product or '?'} at the broker, for this "
        "quantity only (never an account-wide square-off)"
    )


async def _sweep_entry_hold(pending, now: datetime) -> None:
    """One sweep pass over a held ENTRY: apply a resolution, read the book, report. Never adopts.

    Releases ONLY on an operator resolution (BUG-084: no automatic release of any kind). An
    empty book, an unreadable book, an unreadable filled quantity, dead zero-fill rows or any
    ambiguity keep the hold; there is no deadline and no release by date.
    """
    if pending.row_id:
        stored = _db.get_timeout_hold(pending.row_id)
        resolution = (stored or {}).get("resolution")
        if resolution:
            _apply_hold_resolution(pending, resolution)
            return
    if not order_reconcile.due(pending, now, _SWEEP_INTERVAL_SECONDS):
        return
    book = await fetch_orderbook()
    if order_reconcile.get_uncertain(pending.strategy, pending.symbol) is not pending:
        return
    evidence = "order book unreadable" if book is None else "order book empty or no matching row"
    state = pending.state or order_reconcile.UNRESOLVED
    if isinstance(book, list):
        match = order_reconcile.classify_book_detail(
            book, pending.symbol, pending.action, pending.quantity, pending.since,
            strategy=pending.strategy, exclude=_booked_ids_today(pending.symbol),
            identifier="",
        )
        evidence = _match_evidence(match)
        if order_reconcile.release_proof(match):
            # BUG-084: NEVER an automatic release. Dead rows with zero fill are reported as
            # evidence; only the operator (--resolve-entry, picked up above) releases a hold.
            evidence += _DEAD_ZERO_NOTE
        if match.partial:
            state = order_reconcile.PARTIAL_UNRESOLVED
    if state == order_reconcile.WATCHED and not order_reconcile.watch_open(pending, now):
        state = order_reconcile.UNRESOLVED
    changed = state != pending.state or evidence != pending.evidence
    pending.state, pending.evidence = state, evidence
    if changed and pending.row_id:
        _db.update_timeout_hold(pending.row_id, {"state": state, "evidence": evidence})
    if state != order_reconcile.WATCHED and order_reconcile.alert_due(
        pending, now, _UNRESOLVED_ALERT_SECONDS
    ):
        _report_entry_hold(pending, "ENTRY UNRESOLVED")
    _escalate_entry_hold(pending, now)


def _escalate_entry_hold(pending, now: datetime) -> None:
    """Alert-only: a hold with a definite fill, or an old one, is escalated with the exact command.

    Adopts nothing (see orphan_watch); the only outgoing message is hold_telegram's operator alert. Never raises into the sweep.
    """
    try:
        text = orphan_watch.hold_escalation(
            pending, now, orphan_config.get(), live_holds=order_reconcile.entry_holds()
        )
        if text:
            logger.critical(text)
            hold_telegram.notify(pending, text)
    except Exception:  # noqa: BLE001 - an alert must never break the sweep
        logger.exception(f"Entry hold escalation failed for {pending.symbol} [{pending.strategy}]")


async def _absent_exit_decision(pending, now: datetime) -> str:
    """What a held exit that the book shows absent after its watch may do: restore | flat | hold.

    "restore": the broker holds exactly the tracked position (same side, full quantity), so its
    stop may come back. "flat": the broker shows nothing, so no stop is placed and the poll books
    the close. "hold": the position cannot be read, or it is reversed, partial or larger than
    tracked - a stop of the tracked side and size would be wrong, so none is placed and the hold
    stays, alerted. With nothing tracked, the hold is released as before (nothing to protect).
    """
    pos = tracker.find_position(pending.symbol, pending.strategy)
    exchange = getattr(pos, "exchange", "") or settings.exchange
    if pos is not None and not pos.product:
        log_unknown_product_once(pos, "absent-exit decision")
        return "hold"  # unknown product: never flat, never restore a stop
    product = getattr(pos, "product", "")
    own = await tracker.fetch_own_position(pending.symbol, pending.strategy, exchange, product)
    if pos is None:
        logger.warning(
            f"EXIT {pending.symbol} [{pending.strategy}]: absent after the watch and nothing is "
            f"tracked (broker position {own}); hold released"
        )
        return "restore"  # _restore_stop_after_absent_exit is a no-op without a tracked position
    if own == 0:
        # openposition's 0 is also a missing row or a failed read: only a book row proves flat.
        # Anything else goes through the held / restore decision below.
        own = await tracker.fetch_own_position_proven(
            pending.symbol, pending.strategy, exchange, product
        )
    if own == 0:
        return "flat"
    expected = pos.quantity if pos.direction == Direction.LONG else -pos.quantity
    if own is not None and own == expected:
        return "restore"
    if order_reconcile.alert_due(pending, now, _UNRESOLVED_ALERT_SECONDS):
        seen = "cannot be read" if own is None else f"is {own}"
        message = (
            f"EXIT {pending.action} {pending.quantity} {pending.symbol} [{pending.strategy}] is not on "
            f"the broker, but the broker position {seen}, not the tracked {expected}. Stop NOT "
            "restored; the position is UNPROTECTED. Check the broker position and protect or close "
            "it by hand."
        )
        logger.critical(message)
    return "hold"


async def _sweep_late_duplicates(now: datetime) -> None:
    """Look for a timed-out exit's original that landed after the exit was resent.

    Found and DEFINITE (a readable stamp at or after the original send, not an order this engine
    booked, not the resend): it is a duplicate of the exit, handled like any other (closed only
    when the book tags it with this strategy and the broker position shows it). AMBIGUOUS (stamp
    unreadable): alerted, never traded, and still watched. The watch ends after its window.
    """
    for w in order_reconcile.all_late_duplicate_watches():
        if now >= w.until or w.since.date() != now.date():
            logger.info(f"EXIT {w.symbol} [{w.strategy}]: late-duplicate watch ended, no late copy found")
            order_reconcile.clear_late_duplicate_watch(w.strategy, w.symbol)
            continue
        if not order_reconcile.late_due(w, now, _SWEEP_INTERVAL_SECONDS):
            continue
        result = await order_reconcile.reconcile_timed_out_order(
            symbol=w.symbol, action=w.action, quantity=w.quantity, since=w.since,
            fetch_orderbook=fetch_orderbook, attempts=1, delay=0.0, strategy=w.strategy,
            exclude=_booked_ids_today(w.symbol) | w.known_ids,
        )
        if result.outcome == order_reconcile.FILLED:
            order_reconcile.clear_late_duplicate_watch(w.strategy, w.symbol)
            snapshot = SimpleNamespace(
                symbol=w.symbol, strategy=w.strategy, exchange=w.exchange, product=w.product,
                direction=w.direction, quantity=w.pre_exit_quantity,
            )
            late = order_reconcile.Reconciliation(
                order_reconcile.FILLED,
                order_id=next(iter(w.known_ids), "?"),
                duplicate_ids=(result.order_id, *result.duplicate_ids),
                detail="the timed-out original landed after the resend",
            )
            await _handle_duplicate_exit_fills(snapshot, w.action, w.quantity, late)
            continue
        if result.ambiguous_ids and order_reconcile.late_alert_due(w, now, _UNRESOLVED_ALERT_SECONDS):
            ids = ", ".join(result.ambiguous_ids)
            logger.critical(
                f"EXIT {w.symbol} [{w.strategy}]: possible late copy of the resent {w.action} {w.quantity}: "
                f"{ids} (order time unreadable or at the send); not traded. Check the broker position now."
            )


async def _restore_stop_after_absent_exit(pending) -> None:
    """The unconfirmed exit is not on the broker, so the position is still open: re-protect it.

    Clears the stale stop id only when the broker confirms that stop is not working, so the
    tracker poll's missing-stop retry then places a fresh one. A stop still working is left alone.
    """
    pos = tracker.find_position(pending.symbol, pending.strategy)
    if pos is None or not pos.sl_order_id:
        return
    # Hold the leg's exit lock across the stop-status read. A new EXIT or TP signal for this leg
    # that ran during the await would set exit_pending and start cancelling the stop, and the
    # write-back below would then clear that ownership under it. A lock already held means an exit
    # owns the leg now: it re-reads the state itself, so the restore is skipped. `async with` can
    # still wait (a released lock may have a waiter that has not run yet), so everything is read
    # again once the lock is held and again after the status read.
    lock = _get_exit_lock(pending.symbol, pending.strategy)
    if lock.locked():
        logger.info(
            f"EXIT {pending.symbol} [{pending.strategy}]: an exit is running, stop restore skipped"
        )
        return
    async with lock:
        status = (await fetch_order_status(pos.sl_order_id, pos.strategy)).lower()
        if status in ("", "trigger pending", "open", "pending"):
            return  # unknown, or still working: never stack a second stop
        if tracker.find_position(pending.symbol, pending.strategy) is not pos:
            return  # closed or replaced while waiting: nothing left to protect
        if order_reconcile.get_uncertain(pending.strategy, pending.symbol) is not None:
            return  # a new exit was sent and left unconfirmed meanwhile: it owns the position
        pos.sl_order_id = ""
        pos.sl_retry_count = 0
        pos.last_sl_retry_at = None
        pos.exit_pending = False
        logger.critical(
            f"EXIT {pending.symbol} [{pending.strategy}] is not on the broker and its stop is {status}: "
            "the position is open, restoring its stop"
        )


async def _notify_entry_outcome(signal, trade_result, rr: float) -> None:
    """Log the broker's response to the entry order (a warning when it was not accepted)."""
    if trade_result.status == OrderStatus.SUCCESS:
        logger.info(f"Order placed for {signal.symbol}: id={trade_result.order_id}")
    else:
        logger.warning(
            f"Order {trade_result.status.value} for {signal.symbol} [{signal.strategy}]: "
            f"{trade_result.message}"
        )


async def _establish_position(signal, order, quantity: int, trade_result, entry_row_id=None) -> bool:
    """Record the trade, protect it with an SL, and register it for tracking.

    `entry_row_id` is the entry row the caller saved when the broker accepted the order; its fill
    price is filled in here. Without one, the entry row is saved first thing, before any network
    call, so a crash below still leaves it. The caller never saves the entry again.

    Returns False when the execution guard closed the position (a bad fill); the guard's exit
    row is then saved after the entry row, so the entry never reads as an open position. If the
    guard's close order failed and the position is still open, the stop is restored and this
    carries on as a normal tracked entry.
    """
    risk_engine.record_trade(strategy=signal.strategy, symbol=signal.symbol)
    logger.info(f"Capacity: {risk_engine.capacity_status(signal.strategy)}")
    if entry_row_id is None:  # a caller that did not persist the entry yet, or whose write failed
        entry_row_id = save(signal, order, trade_result)
        if entry_row_id is None:
            # The broker holds the position but trades.db has no row: it is still protected and
            # tracked for this session, but a restart cannot restore it. Say so now.
            logger.critical(
                f"ENTRY NOT RECORDED: {signal.symbol} [{signal.strategy}] order {trade_result.order_id} "
                "is open at the broker but could not be written to trades.db. It is managed until the "
                "engine stops; after a restart it will not be tracked. Check trades.db now."
            )

    sl_order_id = await _place_entry_bracket(signal, quantity, trade_result.order_id)
    entry_fill_price = await _fetch_entry_fill(signal, trade_result.order_id)
    # Attach it to the result so db.save persists it. This is the only moment the fill
    # price is cheaply knowable: the broker tradebook is wiped daily, so a number not
    # captured here is gone for good and slippage becomes unmeasurable after the fact.
    trade_result.fill_price = entry_fill_price
    update_entry_fill(entry_row_id, entry_fill_price)

    guard = await _auto_close_on_bad_fill(
        signal, quantity, entry_fill_price, sl_order_id, trade_result.order_id
    )
    if guard is not None and guard.closed:
        _save_bad_fill_exit(signal, quantity, trade_result.order_id, entry_fill_price, guard)
        return False
    if guard is not None:
        sl_order_id = guard.replacement_sl_order_id

    # Register BEFORE anything below that can wait: until the position is tracked it has no
    # close detection and no time exit.
    tracker.register(
        TrackedPosition(
            symbol=signal.symbol,
            strategy=signal.strategy,
            exchange=signal.exchange or settings.exchange,
            product=signal.product or resolved_product(settings, signal.strategy),
            entry_price=signal.entry,
            quantity=quantity,
            sl=signal.sl,
            tp=signal.tp,
            direction=signal.direction,
            entry_order_id=trade_result.order_id,
            sl_order_id=sl_order_id,
            fill_price=entry_fill_price or 0.0,
            context=signal.context or {},
            sig_id=signal.sig_id or "",
        )
    )

    return True


async def _place_entry_bracket(signal, quantity: int, entry_order_id: str) -> str:
    """Place the SL bracket leg (MIS only). Returns the SL order id, or "" if none.

    TP is NOT placed as a broker order — Indian brokers treat a second SELL as a new
    short, causing FUND LIMIT INSUFFICIENT. TP exit is driven by TradingView TP HIT
    signal -> _handle_exit pipeline. SL-M placed here as broker-side safety net.
    CNC: SL-M cancelled at EOD by NSE, no GTT in OpenAlgo — skip bracket entirely.
    CNC exits rely on TradingView EXIT alerts (close < 200 SMA, max hold days).
    """
    product = signal.product or resolved_product(settings, signal.strategy)
    skip_cnc_bracket = product == "CNC" and not settings.bracket_cnc_sl_enabled
    if skip_cnc_bracket:
        logger.info(
            f"Skipping SL bracket for {signal.symbol}: CNC product, "
            "SL-M cancelled at EOD by NSE (bracket.cnc_sl_enabled=false)"
        )
    if not (settings.bracket_enabled and not skip_cnc_bracket):
        return ""

    sl_result, _ = await send_bracket_legs(signal, quantity, entry_order_id)
    sl_order_id = sl_result.order_id if sl_result else ""
    if sl_result and sl_result.status == OrderStatus.SUCCESS:
        logger.info(f"SL confirmed | {signal.symbol} [{signal.strategy}] sl={signal.sl} id={sl_order_id}")
    else:
        logger.error(
            f"SL FAILED | {signal.symbol} [{signal.strategy}]: "
            f"{sl_result.message if sl_result else 'no result'}"
        )
    return sl_order_id


async def _fetch_entry_fill(signal, entry_order_id: str) -> float | None:
    """Fetch the actual entry fill price and log the slippage against the signal."""
    entry_fill_price = await fetch_order_fill_price(entry_order_id, signal.strategy)
    if entry_fill_price:
        slippage = entry_fill_price - signal.entry
        logger.info(
            f"Entry fill: {signal.symbol} avg_price={entry_fill_price:.2f} "
            f"(signal={signal.entry:.2f}, slippage={slippage:+.2f})"
        )
    else:
        logger.warning(f"Entry fill price unavailable for {signal.symbol} id={entry_order_id}")
    return entry_fill_price


def entry_slippage_r(signal, entry_fill_price) -> float:
    """Adverse entry slippage in units of the signal's risk (|entry - sl|).

    Positive means the fill was worse than the signal price (paid up on a long, sold lower on
    a short); negative means it was better. 0.0 when the fill or the risk distance is unknown.
    """
    direction = 1 if signal.direction == Direction.LONG else -1
    return trade_policy.entry_slippage_r(direction, signal.entry, signal.sl, entry_fill_price)


@dataclass(frozen=True)
class BadFillClose:
    """What the execution guard did about a bad entry fill.

    closed is False when the close order did not go through and the position is still open at
    the broker; replacement_sl_order_id is then the stop that was restored so the caller can
    carry on tracking it as a normal protected entry.
    """

    closed: bool
    exit_type: str
    reason: str
    slippage_r: float
    close_order_id: str = ""
    exit_fill_price: float | None = None
    pnl: float = 0.0
    replacement_sl_order_id: str = ""


async def _auto_close_on_bad_fill(
    signal, quantity: int, entry_fill_price, sl_order_id: str, entry_order_id: str = ""
) -> BadFillClose | None:
    """Close immediately if the fill is unusable. None when the fill is acceptable.

    Two cases: the fill landed past TP (negative reward, disproportionately wide SL), or
    adverse slippage exceeded max_entry_slippage_r. The second matters because TP, the runner
    stop and every R figure are anchored to the SIGNAL price, not the fill: TCS 2026-09-30
    filled 0.83R above the signal, so the "TP1 hit" partial exit sold below cost and the
    runner stop (2090.21) sat under the real entry (2091.00). max_entry_slippage_r = 0 disables
    the slippage case.

    The close order's result is checked: if it did not go through and the broker still shows
    the position open, the stop that was cancelled to make room for the close is restored and
    the position stays tracked (closed=False).
    """
    verdict = trade_policy.bad_fill(
        1 if signal.direction == Direction.LONG else -1,
        signal.entry,
        signal.sl,
        signal.tp,
        entry_fill_price,
        settings.max_entry_slippage_r,
    )
    if not verdict.violated:
        return None
    fill_overshot_tp = verdict.kind == trade_policy.TP_OVERSHOT
    slippage_r = verdict.slippage_r

    if fill_overshot_tp:
        exit_type = EXIT_ENTRY_REJECTED_TP_OVERSHOT
        reason = f"fill {entry_fill_price:.2f} overshot TP {signal.tp:.2f} - auto-closed"
    elif verdict.kind == trade_policy.STOP_BREACHED:
        exit_type = EXIT_ENTRY_REJECTED_STOP_BREACHED
        reason = (
            f"fill {entry_fill_price:.2f} is at or beyond the stop {signal.sl:.2f} "
            "(gap through the stop) - auto-closed"
        )
    else:
        exit_type = EXIT_ENTRY_REJECTED_SLIPPAGE
        reason = (
            f"fill {entry_fill_price:.2f} slipped {slippage_r:.2f}R from signal "
            f"{signal.entry:.2f} (max {settings.max_entry_slippage_r:.2f}R) - auto-closed"
        )
    logger.error(
        f"Bad entry fill for {signal.symbol}: {reason} direction={signal.direction.value}"
    )
    sl_cancelled = await cancel_order(sl_order_id, signal.strategy) if sl_order_id else True
    if not sl_cancelled:
        stopped = await _bad_fill_close_blocked_by_stop(
            signal, quantity, entry_order_id, entry_fill_price, exit_type, reason, slippage_r,
            sl_order_id,
        )
        if stopped is not None:
            return stopped
    close_order = build_exit_order(
        symbol=signal.symbol,
        exchange=signal.exchange or settings.exchange,
        quantity=quantity,
        product=signal.product or resolved_product(settings, signal.strategy),
        strategy_tag=signal.strategy,
        direction=signal.direction,
    )
    # Broker order timestamps are whole seconds; keeping microseconds here would make a close
    # stamped in the same second as the send look older than it and be skipped.
    close_started = datetime.now(IST).replace(microsecond=0)
    close_result = await send_order(close_order)
    if close_result.status == OrderStatus.TIMEOUT:
        # A close the broker accepted may not have filled yet when the position is read back,
        # which would read as "still open". The orderbook shows it, and gives the ledger the
        # real order id.
        found = await _find_recent_market_exit_fill(close_order, close_started)
        if found is not None and found.status == OrderStatus.SUCCESS:
            close_result = found
        else:
            # No definite copy. A close that timed out can still fill: a stop restored now could
            # reverse it, and a resend could double it. Only a flat broker position settles it
            # here; otherwise the close is held - watched for a late fill when the book was read
            # clean, held with no end when the book was unreadable or showed ambiguous copies.
            own = await tracker.fetch_own_position(
                signal.symbol, signal.strategy, close_order.exchange, close_order.product
            )
            if own != 0:
                read_clean = found is None
                return await _hold_unconfirmed_bad_fill_close(
                    signal, quantity, close_order, close_started,
                    found.message if found is not None else "the order book shows no copy of it",
                    exit_type, reason, slippage_r, own, watch=read_clean,
                )
            if found is not None:
                close_result = found
    if close_result.status != OrderStatus.SUCCESS and await _position_still_open(signal, close_order):
        return await _restore_protection_after_failed_close(
            signal, quantity, entry_order_id, close_result, exit_type, reason, slippage_r,
            sl_order_id, sl_cancelled,
        )

    exit_fill, pnl = await _bad_fill_close_pnl(signal, quantity, entry_fill_price, close_result)
    risk_engine.record_close(pnl, strategy=signal.strategy, symbol=signal.symbol)
    logger.warning(f"Bad-fill close for {signal.symbol} [{signal.strategy}]: {reason}")
    return BadFillClose(
        closed=True,
        exit_type=exit_type,
        reason=reason,
        slippage_r=slippage_r,
        close_order_id=close_result.order_id,
        exit_fill_price=exit_fill,
        pnl=pnl,
    )


async def _bad_fill_close_blocked_by_stop(
    signal, quantity: int, entry_order_id: str, entry_fill_price, exit_type: str, reason: str,
    slippage_r: float, sl_order_id: str,
) -> BadFillClose | None:
    """The stop refused its cancel. None when it is already gone and the close can go out.

    A stop that filled (a gap through the stop fills it within seconds) already closed the
    position: its own fill is booked as the close and nothing is sent, since a close order
    would open a naked short. A stop still working, part-filled or unreadable keeps the
    position protected, and a close beside it would leave the stop to fire on a flat position;
    the position stays tracked under that stop and the owner is alerted.
    """
    status = (await fetch_order_status(sl_order_id, signal.strategy)).lower()
    if status in ("cancelled", "cancel", "rejected"):
        return None
    if status == "complete":
        logger.warning(
            f"Bad-fill close for {signal.symbol}: stop {sl_order_id} already filled; booking it "
            "as the close, no order sent"
        )
        stop_fill = TradeResult(status=OrderStatus.SUCCESS, order_id=sl_order_id, message="stop filled")
        exit_fill, pnl = await _bad_fill_close_pnl(signal, quantity, entry_fill_price, stop_fill)
        risk_engine.record_close(pnl, strategy=signal.strategy, symbol=signal.symbol)
        logger.warning(f"Bad-fill close for {signal.symbol} [{signal.strategy}]: {reason}")
        return BadFillClose(
            closed=True,
            exit_type=exit_type,
            reason=reason,
            slippage_r=slippage_r,
            close_order_id=sl_order_id,
            exit_fill_price=exit_fill,
            pnl=pnl,
        )
    blocked = TradeResult(
        status=OrderStatus.ERROR,
        message=f"stop {sl_order_id} could not be cancelled (status={status or 'unreadable'}); no close sent",
    )
    return await _restore_protection_after_failed_close(
        signal, quantity, entry_order_id, blocked, exit_type, reason, slippage_r,
        sl_order_id, sl_cancelled=False,
    )


async def _hold_unconfirmed_bad_fill_close(
    signal, quantity: int, close_order, since: datetime, detail: str, exit_type: str,
    reason: str, slippage_r: float, own, *, watch: bool,
) -> BadFillClose:
    """The guard's close timed out with no definite copy on the book and the position not flat.

    Neither adopted nor resent, and no stop is restored: the close may yet show as filled. The
    order is held as unconfirmed (kind EXIT), which keeps the stop retry and any new exit or
    entry off this position until the order-book sweeper settles it. The position stays tracked.
    With `watch` (the book was read clean) the hold carries the late-fill window; the sweeper
    restores the stop only after it, on a clean read with the full position still open. An
    unreadable book or ambiguous copies get no window: nothing but evidence ends the hold.
    """
    watch_until = since + timedelta(seconds=_LATE_FILL_WATCH_SECONDS) if watch else None
    order_reconcile.mark_uncertain(
        order_reconcile.UncertainOrder(
            strategy=signal.strategy, symbol=signal.symbol, action=close_order.action.value,
            quantity=quantity, since=since, kind="EXIT", watch_until=watch_until,
        )
    )
    position = "unknown (broker unreachable)" if own is None else f"{own}"
    waiting = (
        f"watching {_LATE_FILL_WATCH_SECONDS:.0f} s for a late fill before any stop is restored"
        if watch else "held until the broker order book settles it"
    )
    message = (
        f"Bad-fill close for {signal.symbol} [{signal.strategy}] {close_order.action.value} {quantity} "
        f"UNCONFIRMED: {detail}. Broker position: {position}. The stop was cancelled, so the "
        f"position is UNPROTECTED; {waiting}. No order was resent and no stop placed. Check the "
        "broker order book and position now; close or protect it by hand."
    )
    logger.critical(message)
    return BadFillClose(closed=False, exit_type=exit_type, reason=reason, slippage_r=slippage_r)


async def _position_still_open(signal, close_order) -> bool:
    """True unless the broker confirms this strategy is flat on the symbol.

    A close that timed out may still have filled. None (broker unreachable) counts as open:
    the safe assumption is that the position needs protection and tracking.
    """
    broker_qty = await tracker.fetch_own_position(
        signal.symbol, signal.strategy, close_order.exchange, close_order.product
    )
    return broker_qty != 0


async def _bad_fill_close_pnl(
    signal, quantity: int, entry_fill_price, close_result
) -> tuple[float | None, float]:
    """(exit fill, realised P&L) for a bad-fill close, from the two confirmed fills.

    Falls back to the broker's realised delta, as the signal-driven exit does, when the close
    order's own fill cannot be read; that figure can include other closes.
    """
    exit_fill = None
    if close_result.order_id:
        exit_fill = await fetch_order_fill_price(close_result.order_id, signal.strategy)
    if exit_fill and entry_fill_price:
        return exit_fill, leg_pnl(signal.direction, entry_fill_price, exit_fill, quantity)
    pnl_delta, _ = await _book_realised_pnl_delta()
    logger.warning(
        f"Bad-fill close fill unavailable for {signal.symbol}: booking the broker realised "
        f"delta {pnl_delta:,.2f} instead (may include other closes)"
    )
    return None, pnl_delta


async def _restore_protection_after_failed_close(
    signal, quantity: int, entry_order_id: str, close_result, exit_type: str, reason: str,
    slippage_r: float, sl_order_id: str, sl_cancelled: bool,
) -> BadFillClose:
    """The guard's close order failed and the position is open: put the stop back and alert.

    The stop was cancelled to make room for the close, so without this the position would sit
    at the broker unprotected. Restoring it hands the position back to the normal tracked
    path. Only called when the broker shows the position open, never after a close that went
    through, where a restored stop would open a new short. If the stop's cancel itself failed
    the original is still live, and a second full-size stop would leave two that could both
    trigger, so the original is kept instead.
    """
    logger.critical(
        f"Bad-fill close FAILED for {signal.symbol} ({close_result.status.value}: "
        f"{close_result.message}); position still open - keeping it tracked and protected"
    )
    if sl_cancelled:
        sl_order_id = await _place_entry_bracket(signal, quantity, entry_order_id)
    attempted = reason.replace("auto-closed", "auto-close attempted")
    logger.error(
        f"EXIT FAILED {signal.symbol} [{signal.strategy}]: {attempted}; close order failed: "
        f"{close_result.message}"
    )
    return BadFillClose(
        closed=False,
        exit_type=exit_type,
        reason=reason,
        slippage_r=slippage_r,
        replacement_sl_order_id=sl_order_id,
    )


def _save_bad_fill_exit(signal, quantity: int, entry_order_id: str, entry_fill, outcome) -> None:
    """File the guard's close in trades.db as its own exit type (the entry row is saved first)."""
    adverse_per_share = (
        (entry_fill - signal.entry) if signal.direction == Direction.LONG
        else (signal.entry - entry_fill)
    ) if entry_fill else 0.0
    save_execution_exit(
        strategy=signal.strategy,
        symbol=signal.symbol,
        signal_entry=signal.entry,
        sl=signal.sl,
        tp=signal.tp,
        quantity=quantity,
        entry_order_id=entry_order_id,
        exit_order_id=outcome.close_order_id,
        entry_fill=entry_fill,
        exit_fill=outcome.exit_fill_price,
        pnl=outcome.pnl,
        exit_type=outcome.exit_type,
        reason=outcome.reason,
        slippage_r=outcome.slippage_r,
        slippage_rs=adverse_per_share * quantity,
        sig_id=signal.sig_id,
    )


async def handle_message(text: str) -> None:
    """Full sequential pipeline for a single signal message.

    Dispatches to _handle_entry (LONG/SHORT) or _handle_exit (EXIT).
    """
    # 1. Normalize and parse
    normalized = normalize(text)
    signal = parse(normalized)
    if signal is None:
        logger.debug("Unparseable message, skipping")
        return

    # Single-source guard: a strategy whose signals come from the Python runner must not also
    # trade off its Pine alerts (entries AND exits), or every trade would be duplicated.
    if single_source.should_drop_alert(settings.runner, signal.strategy):
        dropped = single_source.record_drop(signal.strategy)
        logger.warning(
            f"Dropped Pine alert for {signal.strategy} {signal.direction.value} "
            f"{signal.symbol}: signal_source is python ({dropped} dropped so far)"
        )
        return

    # Parity guard: while a Python strategy supersedes this Pine tag on the symbol, a Pine ENTRY would be a
    # duplicate paper trade. The alert is kept as a declined row for the comparison. A superseded tag's EXIT passes only when the engine tracks a position for it.
    if signal.direction != Direction.EXIT and single_source.pine_superseded(
        settings.runner, signal.strategy, signal.symbol
    ):
        logger.warning(
            f"Pine entry not traded for {signal.strategy} {signal.direction.value} {signal.symbol}: "
            "the Python strategy is the sole execution source"
        )
        await _decline(
            signal, stage="superseded", reason="the Python strategy is the sole execution source on this symbol"
        )
        return

    # A superseded Pine tag never opens a position on this symbol, so an EXIT with no tracked position can
    # only concern a trade the engine does not own. Letting it reach broker recovery rebuilt a position from
    # the net broker quantity and sent an order (2026-10-13 HINDALCO: BUY 320, an unmanaged long).
    if (
        signal.direction == Direction.EXIT
        and single_source.pine_superseded(settings.runner, signal.strategy, signal.symbol)
        and tracker.find_position(signal.symbol, signal.strategy) is None
    ):
        logger.warning(
            f"Pine exit not acted on for {signal.strategy} {signal.symbol}: the Python strategy owns "
            "this symbol and the engine holds no position for the Pine tag"
        )
        await _decline(
            signal, stage="superseded", reason="exit for a superseded Pine tag with no tracked position"
        )
        return

    logger.bind(symbol=signal.symbol).info(
        f"Parsed signal: {signal.strategy} {signal.direction.value} {signal.symbol} "
        f"entry={signal.entry} sl={signal.sl} tp={signal.tp}"
    )
    await dispatch_signal(signal)


async def dispatch_signal(signal: Signal) -> None:
    """Validate a parsed Signal and route it to the entry or exit path.

    Shared by handle_message (Telegram text) and the Python runner (real Signal objects),
    so both sources pass through exactly the same gates.
    """
    # 1b. Freshness. Source-independent and ENTRY-only: a signal that has aged past
    # stale_signal_seconds by the time it gets here - for any reason - must never open a
    # position. EXITs are exempt: closing risk must always stay possible.
    origin = freshness.current_origin()
    if origin is not None and signal.direction != Direction.EXIT:
        age = freshness.stale_age(origin, settings.stale_signal_seconds)
        if age is not None:
            reason = f"stale by {age:.0f}s (limit {settings.stale_signal_seconds}s)"
            logger.warning(f"Refusing stale entry {signal.strategy} {signal.symbol}: {reason}")
            await _decline(signal, stage="stale", reason=reason)
            return

    # 2. Validate
    result = validate(signal)
    if result.status != ValidationStatus.VALID:
        logger.info(f"Signal {result.status.value}: {result.reason}")
        await _decline(signal, stage=f"validator:{result.status.value}", reason=result.reason or "")
        return

    # 3. Dispatch based on direction.
    # contextualize tags every line emitted downstream with the symbol, so a whole
    # trade can be pulled out of the log with a single grep.
    with logger.contextualize(symbol=signal.symbol):
        if signal.direction == Direction.EXIT:
            await _handle_exit(signal)
        else:
            await _handle_entry(signal)


def _check_order_scope_config() -> None:
    """Abort startup when the configuration could ever produce an order other than NSE+MIS / NSE+CNC.

    allow_off_hours_testing is not validated here: its MIS-to-CNC override is a runtime path, and
    the sender accepts that NSE+CNC order.
    """
    profile_products = {
        name: (profile or {}).get("product", "")
        for name, profile in (settings.strategy_profiles or {}).items()
    }
    try:
        validate_order_scope_config(settings.exchange, settings.product, profile_products)
    except ValueError as exc:
        logger.critical(f"Startup aborted: {exc}")
        raise SystemExit(f"Startup aborted: {exc}") from exc


def main() -> None:
    """Entry point — start the signal engine with position tracker."""
    setup_logger()
    _check_order_scope_config()

    if startup.run_health_check_cli(sys.argv):
        return
    if startup.run_test_signal_cli(sys.argv, handle_message):
        return

    startup.log_startup_banner()
    startup.start_engine(risk_engine, tracker, handle_message, dispatch_signal)


if __name__ == "__main__":
    main()
