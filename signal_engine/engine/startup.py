"""Process startup, CLI flags, and engine lifecycle.

Separated from main.py so the trading pipeline is not interleaved with process
wiring. Collaborators (risk engine, tracker, message handler) are passed in
rather than imported, so this module holds no global state of its own.
"""

import asyncio
import math
import signal as signal_module
import sys
from datetime import datetime

from loguru import logger

from signal_engine.engine import executor as _executor
from signal_engine.intake import ingest_outbox
from signal_engine.engine import mode_guard, order_reconcile
from signal_engine.engine.api_client import fetch_available_capital, fetch_trading_mode
from signal_engine.common.config import eod_time_for, resolved_product, settings
from signal_engine.engine.db import fetch_last_entry_trade, set_trade_mode
from signal_engine.engine.executor import (
    ALLOWED_ORDER_PRODUCTS,
    UNRESOLVED_BROKER_IDENTITIES,
    unresolved_identity_key,
)
from signal_engine.intake.listener import drain_inflight, start_listener
from signal_engine.common.logger_setup import set_mode as set_log_mode
from signal_engine.engine.models import Direction
from signal_engine.pipeline import service, single_source
from signal_engine.engine.runtime import apply_trade_mode, log_effective_limits
from signal_engine.common.timeutils import IST
from signal_engine.engine.tracker import TimeExitScheduler, TrackedPosition

# ---------------------------------------------------------------------------
# CLI flag handling
# ---------------------------------------------------------------------------


def run_health_check_cli(argv) -> bool:
    """Handle --smoke-test / --dry-run. Returns True if the flag was handled.

    Exits the process with 0 (all checks passed) or 1 (any failure).
    """
    if not ("--smoke-test" in argv or "--dry-run" in argv):
        return False

    from signal_engine.engine.smoke_test import run_dry_run, run_smoke_test

    is_dry = "--dry-run" in argv

    async def _run_checks():
        report = await run_dry_run() if is_dry else await run_smoke_test()
        report.print()
        sys.exit(0 if report.all_passed else 1)

    try:
        asyncio.run(_run_checks())
    except KeyboardInterrupt:
        sys.exit(1)
    return True


def read_test_signal_text(argv) -> str:
    """Resolve the --test signal text from an inline arg, --test-file, or stdin."""
    idx = argv.index("--test")
    if idx + 1 < len(argv) and not argv[idx + 1].startswith("--"):
        return argv[idx + 1]
    if "--test-file" in argv:
        fidx = argv.index("--test-file")
        if fidx + 1 < len(argv):
            with open(argv[fidx + 1]) as f:
                return f.read().strip()
        logger.error("--test-file requires a path argument")
        sys.exit(1)
    logger.info("Reading signal from stdin (paste signal, then Ctrl+D):")
    return sys.stdin.read().strip()


def run_test_signal_cli(argv, handle_message) -> bool:
    """Handle --test mode: process one signal, then exit. True if handled."""
    if "--test" not in argv:
        return False

    signal_text = read_test_signal_text(argv)
    if not signal_text:
        logger.error("No signal text provided")
        sys.exit(1)

    asyncio.run(process_test_signal(signal_text, handle_message))
    sys.exit(0)


async def process_test_signal(text: str, handle_message) -> None:
    """Process a single test signal through the full pipeline, then exit.

    Used with --test CLI flag for manual live market testing without Telegram.
    """
    logger.info("Signal Engine TEST MODE — processing single signal")

    if settings.test_qty_cap > 0:
        logger.info(f"Test qty cap active: max {settings.test_qty_cap} shares per order")
    else:
        logger.warning("test_qty_cap is 0 (disabled) — full position sizing will be used")

    # Detect trading mode for logging
    mode_str, is_analyze = await fetch_trading_mode()
    mode_label = "ANALYZE" if is_analyze else "LIVE"
    logger.info(f"Trading mode: {mode_label}")

    capital = await fetch_available_capital()
    if capital > 0:
        logger.info(f"Available capital: {capital:,.2f} INR")

    logger.info(f"Input signal:\n{text}")
    await handle_message(text)
    logger.info("Test signal processing complete")


def log_config_problems() -> list:
    """Report config.yaml problems that would otherwise fail silently.

    Warnings, not a refusal: a config with a missing -live twin still trades correctly
    today, and refusing to start over it would be worse than the gap. What matters is that
    the gap is SAID OUT LOUD every session instead of being discovered on promotion day.

    Also names every registered strategy that has no engine channel, so "measured, not
    traded" reads as a decision in the log rather than an absence from it.
    """
    from signal_engine.engine import strategies
    from signal_engine.common.config import validate_channels

    problems = validate_channels(settings.telegram_channels)
    for problem in problems:
        logger.warning(f"Config: {problem}")

    configured = {ch.name.lower() for ch in settings.telegram_channels}
    for tag, meta in sorted(strategies.REGISTRY.items()):
        if meta.channel_base is None:
            logger.info(
                f"Strategy {tag}: no engine channel by design"
                + (f" - {meta.note}" if meta.note else "")
            )
            continue
        missing = [
            f"{meta.channel_base}-{phase}"
            for phase in ("analyze", "live")
            if f"{meta.channel_base}-{phase}" not in configured
        ]
        if missing:
            problems.append(f"Strategy {tag} has no {', '.join(missing)} channel")
            logger.warning(
                f"Config: strategy {tag} is registered with channel base "
                f"'{meta.channel_base}' but {', '.join(missing)} is not in "
                "telegram.channels"
            )
    return problems


def log_startup_banner() -> None:
    """Log the effective configuration the engine is about to run with."""
    from signal_engine.engine import orphan_config

    orphan_config.get()  # fail fast: a missing or invalid orphan_watch section stops start-up
    logger.info("Signal Engine starting")
    log_config_problems()
    logger.info(f"Sizing mode: {settings.sizing_mode}")
    if settings.use_day_start_capital:
        logger.info("Day-start capital: enabled (equal risk per trade)")
    logger.info(f"Min R:R: {settings.min_rr}")
    logger.info(f"Position poll interval: {settings.poll_interval}s")
    for ch in settings.telegram_channels:
        where = "outbox only" if ch.id is None else ch.id
        logger.info(f"Telegram channel: {ch.name} ({where})")


# ---------------------------------------------------------------------------
# Startup health checks
# ---------------------------------------------------------------------------


async def run_startup_health_checks():
    """Run pre-flight checks before accepting any signals.

    A critical failure aborts startup and is logged at CRITICAL here, immediately.
    Warnings are logged and do not stop the start.

    Returns the SmokeTestReport if the engine may start, or None if startup must
    abort (the failure has already been logged).
    """
    from signal_engine.engine.smoke_test import _CRITICAL_CHECKS, _WARNING_CHECKS, run_startup_checks

    startup_report = await run_startup_checks()
    startup_report.print()

    failed_critical = [
        c for c in startup_report.checks if not c.passed and c.name in _CRITICAL_CHECKS
    ]
    failed_warnings = [
        c for c in startup_report.checks if not c.passed and c.name in _WARNING_CHECKS
    ]

    if failed_warnings:
        warn_lines = "\n".join(f"  WARN {c.name}: {c.message}" for c in failed_warnings)
        logger.warning(f"Startup warnings (non-fatal):\n{warn_lines}")

    if failed_critical:
        fail_lines = "\n".join(f"  FAIL {c.name}: {c.message}" for c in failed_critical)
        logger.critical(f"Startup checks FAILED — aborting:\n{fail_lines}")
        return None

    return startup_report


# ---------------------------------------------------------------------------
# Position reconciliation
# ---------------------------------------------------------------------------

#: OpenAlgo reports the product either in full or as the broker's single-letter code,
#: depending on the broker. Both spellings have to be recognised as "still open".
_BROKER_PRODUCT_CODES = {"MIS": "I", "CNC": "C", "NRML": "M"}


def _configured_products() -> set:
    """Every product this engine may hold a position under, in both spellings.

    This used to be settings.product alone. A strategy with a
    strategy_profiles.<TAG>.product override (CNC, say) therefore had its still-open
    position filtered OUT of open_broker_positions — and the loop below, finding the symbol
    absent from open_broker_symbols but present in by_symbol, booked it as a reconciled
    EXIT. That closes a live position in the ledger while it is still open at the broker.
    Latent while every profile is MIS; a correctness bug the day one is not.
    """
    products = {str(settings.product or "").upper()}
    for profile in (settings.strategy_profiles or {}).values():
        product = (profile or {}).get("product")
        if product:
            products.add(str(product).upper())
    products.discard("")
    return products | {_BROKER_PRODUCT_CODES[p] for p in products if p in _BROKER_PRODUCT_CODES}


def _row_product(row: dict) -> str:
    """The broker row's product when it is exactly MIS or CNC, else "" (unknown)."""
    product = row.get("product")
    return product if isinstance(product, str) and product in ALLOWED_ORDER_PRODUCTS else ""


def _open_broker_rows(positions, unmanaged: list | None = None) -> list:
    """The non-flat broker rows this engine must restore.

    A row whose product is exactly MIS or CNC is always kept (configured or not): it goes to the
    restore path, which attributes it or reports it as unattributed. Any other non-flat row (a
    missing/empty/raw broker code, NRML) is kept only when its symbol relates to an entry
    trade of ours (today, or a still-open earlier one), so it stays in the open-position
    evidence and is reported; it is never tracked. A row with no such relation is appended to
    `unmanaged` so the caller can flag and count it. Flat rows are skipped silently.
    """
    kept = []
    for p in positions:
        if int(p.get("quantity", 0)) == 0:
            continue
        if _row_product(p):
            # MIS or CNC, configured or not: an open row of ours or someone's must reach the
            # restore path, where attribution finds an owner or reports it (never silent).
            kept.append(p)
        elif _gather_candidate_entries(p.get("symbol", ""), overnight=True):
            kept.append(p)
        elif unmanaged is not None and not _row_product(p):
            unmanaged.append(p)
    return kept


def _book_is_valid(positions) -> bool:
    """True for a list of dict rows whose quantity parses as an integer (an empty list is valid).

    Anything else (None, a non-list, a list with a non-dict row or an unparseable quantity) is
    an unusable book: nothing is reconciled and the readiness flag is not set.
    """
    if not isinstance(positions, list):
        return False
    try:
        for p in positions:
            if not isinstance(p, dict):
                return False
            int(p.get("quantity", 0))
    except (TypeError, ValueError):
        return False
    return True


async def reconcile_open_positions(risk_engine, tracker) -> None:
    """Reconcile stored open_positions against the broker and restore tracker state.

    Without restoration the in-memory tracker is empty after a restart, so any
    subsequent TP HIT alert hits the fallback path with EXIT-signal zeroes
    (entry=sl=tp=0) and the partial-exit SL re-placement is skipped, leaving the
    runner qty un-protected. RBLBANK incident, 2026-05-04.

    Also detects the OPPOSITE gap: a position trades.db still shows as open, but the broker
    already closed it (e.g. a stop-loss filled while the engine was crash-looping). The
    original version of this function only ever walked the broker's currently-NONZERO
    positions, so a closed position simply never appeared anywhere in it - trades.db and the
    risk engine's realised-loss counters stayed wrong indefinitely, silently, with nothing to
    point at. HINDALCO incident, 2026-09-08: a stopped-out BREAKOUT position was correctly flat
    at the broker (realized loss -363.80) while trades.db and the daily-loss counter both still
    thought it was open.
    """
    from signal_engine.engine import db

    locally_open = db.fetch_all_open_positions()
    nothing_known = risk_engine.total_open_positions() <= 0 and not locally_open
    # Unresolved entry holds come back first (any date), whatever the broker answers below.
    _restore_entry_holds(risk_engine)

    from signal_engine.engine.api_client import fetch_positionbook

    # The positionbook is read even when the risk counters and trades.db show nothing open: a
    # broker position of ours that neither knows about (empty trades.db, CNC or raw product)
    # must still be reported. Unreachable OpenAlgo: same warning and skip as before.
    # fetch_positionbook returns None on ANY failure (exception after its bounded retries, or a
    # non-success status) and a list - possibly empty - only for a book it really read. A
    # failure is therefore never an empty/flat book: nothing below runs on it, so no close is
    # booked from absent rows and no counter is reset.
    positions = await fetch_positionbook()
    if not _book_is_valid(positions):
        logger.warning("Position reconciliation: could not fetch positionbook, skipping")
        return
    # In-memory registry for main._recover_position_from_broker: rebuilt from this run only.
    # Cleared once the book is known good (an unreadable book keeps the previous run's set and
    # the previous readiness value). Readiness is set only AFTER the registry is filled below
    # (or at the nothing-known return, where an empty registry is the complete answer): the
    # fill follows awaits, and a reader must not see "ready" over a half-built registry. A
    # failure between the clear and the fill leaves the previous readiness value.
    UNRESOLVED_BROKER_IDENTITIES.clear()
    _executor.UNRESOLVED_STARTUP_KEYS.clear()
    _executor.UNRESOLVED_MANUAL_KEYS.clear()
    _readd_hold_registry()  # held entries stay unresolved across the rebuild
    if nothing_known and not any(int(p.get("quantity", 0)) != 0 for p in positions):
        _executor.UNRESOLVED_REGISTRY_READY = True  # valid book, nothing unresolved: empty set
        return

    configured_product = settings.product  # no longer a default: the broker row's product wins
    unmanaged: list = []
    open_broker_positions = _open_broker_rows(positions, unmanaged)
    # Every non-flat row whose product is not exactly MIS/CNC is reported once, here, and is
    # never tracked (_restore_tracker_positions skips it): unknown stays unknown.
    unresolved: list = []  # rows kept visible, never tracked (see _log_unresolved_summary)
    for row in unmanaged + [p for p in open_broker_positions if not _row_product(p)]:
        _log_unknown_product_row(row)
        unresolved.append(_unresolved_entry(row, "unknown product"))
    open_broker_symbols = {p.get("symbol", "") for p in open_broker_positions}
    booked: set = set()  # id() of the local legs closed below; the hidden-leg pass skips them

    for pos in locally_open:
        symbol = pos["symbol"]
        # The exclusion is by identity (symbol, exchange, product), not by symbol alone.
        leg_prod = resolved_product(settings, pos["strategy"])
        same = [
            p for p in positions
            if p.get("symbol", "") == symbol
            and (not p.get("exchange") or p.get("exchange") == settings.exchange)
        ]
        open_same = [p for p in same if int(p.get("quantity", 0)) != 0]
        if any(not _row_product(p) for p in open_same):
            # An open row of unrecognised product on this symbol could be this very leg: never
            # book a close, whatever the other rows say. It stays unresolved.
            logger.warning(
                f"Reconciliation: {symbol} ({pos['strategy']}) is open in trades.db and the broker "
                "shows an open row of unrecognised product on the same symbol that could be it - "
                "no close is booked, left unresolved"
            )
            continue
        # A leg whose own product is unknown has no identity to compare: any row speaks for it.
        if any(not leg_prod or _row_product(p) == leg_prod for p in open_same):
            continue  # still genuinely open - handled by the restore path below
        # Only a flat row of this leg's own product (or of no recognised product) can speak for
        # it; an open row of another product on the symbol neither hides nor authorizes a close.
        flat = [
            p for p in same
            if int(p.get("quantity", 0)) == 0 and (not leg_prod or _row_product(p) in (leg_prod, ""))
        ]
        flat = [p for p in flat if _row_product(p) == leg_prod] or flat
        if len(flat) > 1:
            logger.warning(
                f"Reconciliation: {symbol} ({pos['strategy']}) is open in trades.db and "
                f"{len(flat)} flat broker rows could be it - cannot tell which, no close booked"
            )
            continue
        broker_row = flat[0] if flat else None
        if broker_row is None and open_same:
            logger.warning(
                f"Reconciliation: {symbol} ({pos['strategy']}) is open in trades.db, the broker "
                f"shows no {leg_prod} row for it and the symbol is open under another product - "
                "no close is booked, left as-is"
            )
            continue
        if broker_row is None:
            logger.warning(
                f"Reconciliation: {symbol} ({pos['strategy']}) is open in trades.db but the "
                "broker has no record of it at all - cannot recover a P&L, leaving as-is"
            )
            continue
        same_identity_legs = sum(
            1 for other in locally_open
            if other["symbol"] == symbol
            and resolved_product(settings, other["strategy"]) == leg_prod
        )
        if same_identity_legs > 1:
            # The broker's realised figure is for one (symbol, product) row: with two strategies
            # of the SAME product on it, booking it for each would count it twice and charge
            # one with the other's result. Legs of another product do not take part.
            logger.critical(
                f"Reconciliation: {symbol} ({leg_prod or 'unknown product'}) has a flat broker row "
                f"but {pos['strategy']} and at least one other strategy both show it open in "
                "trades.db under the same product; the broker's P&L is for the whole row, so "
                "no close is booked for it. Check the trade book and the risk counters."
            )
            continue
        pnl = float(broker_row.get("today_realized_pnl", broker_row.get("pnl", 0)) or 0)
        fill_price = float(broker_row.get("ltp", 0) or 0)
        note = (
            f"Reconciled at startup: broker shows {symbol} flat with realized P&L {pnl:+.2f}, "
            "but trades.db had no EXIT recorded - likely closed while the engine was down."
        )
        logger.warning(note)
        db.save_reconciled_exit(
            pos["strategy"],
            symbol,
            pos["entry"],
            pos["sl"],
            pos["tp"],
            pos["quantity"],
            fill_price,
            pnl,
            note,
            sig_id=pos.get("sig_id"),
        )
        # The broker's figure includes the partial legs, which already reached the risk counters
        # when they filled: book only what is left (the ledger row above keeps the full figure).
        risk_engine.record_close(
            pnl - pos.get("legs_pnl", 0.0), strategy=pos["strategy"], symbol=symbol
        )
        booked.add(id(pos))

    # Rows no strategy can own (unrecognised product, no entry of ours on the symbol) still
    # occupy a broker position: they count in the pooled live total.
    # KNOWN LIMITATION (not changed): this pooled count is every non-flat broker row, so it can
    # include manual CNC and unrelated NRML rows and then reduce entry capacity.
    actual_open = len(open_broker_positions) + len(unmanaged)

    if risk_engine.isolates_per_strategy:
        # ANALYZE: each strategy's own open_positions counter is corrected independently.
        # Broker positions don't carry a strategy tag — attribute each one to the strategy
        # of the matching still-open LOCAL position (locally_open rows do carry it).
        open_by_strategy: dict = {}
        unattributed = 0
        locally_open_by_symbol = {pos["symbol"]: pos for pos in locally_open}
        for p in open_broker_positions:
            local = locally_open_by_symbol.get(p.get("symbol", ""))
            if local is None:
                unattributed += 1
                continue
            open_by_strategy[local["strategy"]] = open_by_strategy.get(local["strategy"], 0) + 1
        if unattributed:
            logger.warning(
                f"Position reconciliation: {unattributed} broker position(s) have no local "
                "record at all — cannot attribute to a strategy, excluded from per-strategy correction"
            )

        # Every bucket the risk engine has loaded is included, not just the ones with a
        # position right now — otherwise a strategy carrying a stale non-zero counter and NO
        # local open rows is never visited and keeps that phantom slot all day. At
        # max_open_positions=2 one phantom slot is half the account's capacity.
        known_strategies = (
            set(open_by_strategy)
            | {pos["strategy"] for pos in locally_open}
            | risk_engine.known_strategies()
        )
        for strategy in known_strategies:
            actual = open_by_strategy.get(strategy, 0)
            stored = risk_engine.open_positions_for(strategy)
            if actual != stored:
                logger.warning(
                    f"[{strategy}] Position mismatch: stored open_positions={stored}, "
                    f"broker reports {actual} open — correcting and persisting"
                )
                risk_engine.set_open_positions(strategy, actual)
            else:
                logger.info(
                    f"[{strategy}] Position reconciliation: stored={stored} matches broker={actual}"
                )
    else:
        # LIVE: one shared counter across every strategy — every strategy name resolves
        # to the same pooled bucket (RiskEngine._key), so correct it ONCE against the
        # broker's TOTAL, never per-strategy (that would overwrite the shared total with
        # each strategy's own partial count in turn, last one winning).
        representative_strategy = locally_open[0]["strategy"] if locally_open else "live"
        stored = risk_engine.open_positions_for(representative_strategy)
        if actual_open != stored:
            logger.warning(
                f"Position mismatch (pooled live counter): stored open_positions={stored}, "
                f"broker reports {actual_open} open — correcting and persisting"
            )
            risk_engine.set_open_positions(representative_strategy, actual_open)
        else:
            logger.info(
                f"Position reconciliation (pooled live counter): stored={stored} matches "
                f"broker={actual_open}"
            )

    sl_orders = await _recover_sl_order_ids(open_broker_positions)
    unmatched: list = []
    ambiguous_symbols: set = set()
    mismatched: set = set()
    restored = _restore_tracker_positions(
        tracker,
        open_broker_positions,
        configured_product,
        sl_orders,
        unmatched=unmatched,
        ambiguous_symbols=ambiguous_symbols,
        unresolved=unresolved,
        mismatched=mismatched,
    )
    _log_unmatched_positions(unmatched, ambiguous_symbols)
    UNRESOLVED_BROKER_IDENTITIES.update(
        unresolved_identity_key(u["symbol"], u["exchange"]) for u in unresolved
    )
    _executor.UNRESOLVED_STARTUP_KEYS.update(
        unresolved_identity_key(u["symbol"], u["exchange"]) for u in unresolved
    )
    _executor.UNRESOLVED_REGISTRY_READY = True  # the registry is complete only from here
    if restored > 0:
        logger.info(f"Tracker restoration complete: {restored}/{actual_open} position(s) restored")
    risk_engine.seed_concentration((p.strategy, p.symbol) for p in tracker.tracked_positions())
    await _book_legs_hidden_by_another_strategy(
        [leg for leg in locally_open if id(leg) not in booked],
        open_broker_symbols, tracker, risk_engine, mismatched,
    )
    _log_unresolved_summary(unresolved)
    _log_entry_holds_summary()


def _pnl_text(row: dict) -> str:
    """The broker row's own unrealised P&L as text, or 'unrealised P&L unavailable'.

    Only a value that parses as a finite number counts (a genuine 0 is reported as 0); a
    missing, None, non-numeric, NaN or infinite value is unavailable - never shown as 0.
    """
    raw = row.get("pnl")
    if raw is None or isinstance(raw, bool):
        return "unrealised P&L unavailable"
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return "unrealised P&L unavailable"
    if not math.isfinite(value):
        return "unrealised P&L unavailable"
    return f"broker unrealised P&L {value:.2f}"


def _unresolved_entry(row: dict, reason: str) -> dict:
    """What the unresolved-positions summary keeps of a broker row (a snapshot, no ownership)."""
    return {
        "symbol": row.get("symbol", ""), "exchange": row.get("exchange"),
        "product": row.get("product"), "quantity": row.get("quantity", 0),
        "reason": reason, "pnl_text": _pnl_text(row),
    }


def _log_entry_holds_summary() -> None:
    """Aggregate line for the held (unresolved) entries, after the restore."""
    holds = order_reconcile.entry_holds()
    if holds:
        listed = "; ".join(
            f"{h.strategy}/{h.symbol}/{h.exchange}/{h.action} {h.quantity} {h.state} "
            f"since={h.since.isoformat()} row_id={h.row_id} evidence={h.evidence or 'none'}"
            for h in holds
        )
        logger.critical(f"Unresolved entry holds: count={len(holds)}: {listed}")


def _log_unresolved_summary(unresolved: list) -> None:
    """ONE summary line per startup of the broker rows the engine holds no ownership of.

    Unknown-product, product-mismatch and unattributed rows are still open at the broker and
    in the pooled count, but are never tracked and never part of strategy P&L or the risk
    counters. The line only aggregates (ERROR, replacing the earlier WARNING so there is ONE
    summary line): each row's own CRITICAL, where it has one, is logged where the row is found,
    so no row is reported at CRITICAL twice.
    """
    if not unresolved:
        logger.info("Unresolved broker positions: count=0")
        return
    listed = "; ".join(
        f"{u['symbol']} exchange={u['exchange']!r} product={u['product']!r} qty={u['quantity']} "
        f"reason={u['reason']} {u['pnl_text']}"
        for u in unresolved
    )
    logger.error(
        f"Unresolved broker positions: count={len(unresolved)}, not tracked, not in strategy "
        f"P&L: {listed}"
    )


async def _book_legs_hidden_by_another_strategy(
    locally_open, open_broker_symbols, tracker, risk_engine, mismatched=frozenset()
) -> None:
    """Book the close of a leg that the broker's net position hides behind another strategy's.

    The flat-symbol check above only sees a symbol the broker shows flat, and the restore only
    adopts legs on the broker's net side. HDFCBANK 2026-10-28: EVWAP's 259 short was stopped
    out (BUY 259 @ 678.6, its own stop order) while BREAKINGTRADE held 131 long, so the symbol
    was not flat, the short was not restored, and its -1,049 was never booked. A leg is booked
    only on its own completed closing order (same strategy tag, opposite side, full size);
    without one it is alerted, never guessed.
    """
    from signal_engine.engine import db
    from signal_engine.engine.api_client import fetch_order_fill_price, fetch_orderbook

    hidden = [
        leg for leg in locally_open
        if leg["symbol"] in open_broker_symbols
        and tracker.find_position(leg["symbol"], leg["strategy"]) is None
        # A product-mismatch leg is deliberately untracked and already reported: never booked.
        and (leg["symbol"].upper(), leg["strategy"].upper()) not in mismatched
    ]
    if not hidden:
        return
    book = await fetch_orderbook()
    if book is None:
        logger.critical(
            f"Reconciliation: legs {[(leg['strategy'], leg['symbol']) for leg in hidden]} are open in "
            "trades.db, not tracked, and the order book is unreadable - verify them at the broker"
        )
        return

    async def read_book():
        return book

    for leg in hidden:
        is_long = leg["direction"] == "LONG"
        result = await order_reconcile.reconcile_timed_out_order(
            symbol=leg["symbol"], action="SELL" if is_long else "BUY", quantity=leg["quantity"],
            since=_executed_at_ist(leg["executed_at"]), fetch_orderbook=read_book,
            attempts=1, delay=0.0, strategy=leg["strategy"],
        )
        if result.outcome != order_reconcile.FILLED:
            logger.critical(
                f"Reconciliation: {leg['symbol']} [{leg['strategy']}] {leg['direction']} "
                f"{leg['quantity']} is open in trades.db but not tracked, and no closing order of its "
                f"own was found ({result.outcome}) - verify it at the broker"
            )
            continue
        exit_price = await fetch_order_fill_price(result.order_id, leg["strategy"]) or 0.0
        base = leg.get("fill_price") or leg["entry"]
        pnl = (exit_price - base) * leg["quantity"] * (1 if is_long else -1) if exit_price else 0.0
        note = (
            f"Reconciled at startup: {leg['symbol']} closed by this strategy's own order "
            f"{result.order_id} at {exit_price:.2f} while another strategy held the symbol."
        )
        logger.warning(note)
        db.save_reconciled_exit(
            leg["strategy"], leg["symbol"], leg["entry"], leg["sl"], leg["tp"], leg["quantity"],
            exit_price, pnl, note, sig_id=leg.get("sig_id"), order_id=result.order_id,
        )
        risk_engine.record_close(pnl, strategy=leg["strategy"], symbol=leg["symbol"])


def _executed_at_ist(executed_at: str) -> datetime:
    """trades.db stores naive IST; an unreadable stamp falls back to the start of today."""
    try:
        stamp = datetime.fromisoformat(executed_at)
    except (TypeError, ValueError):
        stamp = datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=IST)


#: Order types that ARE the bracket stop. A working LIMIT order is something else entirely
#: and must never be cancelled as if it were the stop.
_SL_ORDER_TYPES = ("SL-M", "SL", "SLM", "SL-LIMIT")

#: Order statuses that mean the order is still working at the broker. Anything else
#: (complete, cancelled, rejected) is not a stop that needs cancelling before an exit.
_WORKING_STATUSES = ("open", "trigger pending", "trigger_pending", "pending", "placed")


async def _recover_sl_order_ids(open_broker_positions) -> dict:
    """Live stop-order ids for the symbols still open, from the broker orderbook.

    Two kinds of key: (SYMBOL, STRATEGY, ACTION) -> (order id, quantity) for a stop carrying a
    strategy tag (_match_owned_sl_orders), and SYMBOL -> order id for an untagged stop
    (_match_open_sl_orders). Sandbox rows carry their tag; live rows are tagged by OpenAlgo's
    orderbook_service (attach_strategy, from the strategy book), and a live order with no
    strategy-book record comes back with an empty tag, which is the untagged case.

    Best-effort: an unreachable orderbook leaves every restored position without a stop id,
    which is exactly the pre-2026-09-11 behaviour — worse than knowing, but not worse than
    failing startup over it. It is logged loudly because the consequence (a rejected exit)
    shows up much later and looks like something else.
    """
    if not open_broker_positions:
        return {}
    from signal_engine.engine.api_client import fetch_orderbook

    orderbook = await fetch_orderbook()
    if orderbook is None:
        logger.warning(
            "SL recovery: could not fetch the orderbook — restored positions will have no "
            "stop-order id, so an exit signal may be rejected as a new short "
            "(FUND LIMIT INSUFFICIENT). Verify open stops manually."
        )
        return {}
    # A stop that carries a strategy tag belongs to that strategy only, so it is keyed by its
    # owner; only an untagged stop (empty tag on the row) stays keyed by symbol.
    untagged = [o for o in orderbook or [] if isinstance(o, dict) and not _stop_owner(o)]
    open_symbols = {str(p.get("symbol", "")).upper() for p in open_broker_positions}
    # An untagged stop is adopted by symbol AND product (the row's own, MIS or CNC): a CNC stop
    # must not land on a MIS leg or the reverse, and a stop row with an empty/unknown product
    # is adopted by nobody. Key: "SYMBOL|PRODUCT".
    recovered = {}
    for p in open_broker_positions:
        sym, prod = str(p.get("symbol", "")).upper(), _row_product(p)
        group = [
            o for o in untagged
            if str(o.get("symbol") or "").upper() == sym and o.get("product") == prod
        ]
        order_id = _match_open_sl_orders(group).get(sym) if prod else None
        if order_id:
            recovered[f"{sym}|{prod}"] = order_id
    # Entry-order products, for the restore's optional cross-check ("ENTRY|<order id>").
    for o in orderbook or []:
        if not isinstance(o, dict) or _is_working_stop(o):
            continue
        order_id = str(o.get("orderid") or o.get("order_id") or "")
        if order_id and str(o.get("symbol") or "").upper() in open_symbols and (
            o.get("product") in ALLOWED_ORDER_PRODUCTS
        ):
            recovered[f"ENTRY|{order_id}"] = o["product"]
    owned = {k: v for k, v in _match_owned_sl_orders(orderbook).items() if k[0] in open_symbols}
    # Only a stop on the exit side of the broker's position protects it: an entry-side tagged
    # stop does not clear the warning. Per leg, _restore_tracker_positions warns for a leg whose
    # symbol is covered here only by another strategy's stop.
    exit_side = {
        str(p.get("symbol", "")).upper(): "SELL" if int(p.get("quantity", 0) or 0) > 0 else "BUY"
        for p in open_broker_positions
    }
    covered = {k[0] for k in owned if k[2] in (exit_side.get(k[0]), "")}
    recovered_symbols = {k.split("|")[0] for k in recovered if not k.startswith("ENTRY|")}
    missing = open_symbols - recovered_symbols - covered
    if recovered_symbols or owned:
        logger.info(
            "SL recovery: matched working stop orders for "
            f"{sorted(recovered_symbols | {k[0] for k in owned})}"
        )
    recovered.update(owned)
    if missing:
        logger.warning(
            f"SL recovery: no working stop order found for {sorted(missing)} — these "
            "positions are restored WITHOUT broker-side stop protection recorded."
        )
    return recovered


def _match_open_sl_orders(orderbook) -> dict:
    """symbol -> order id of the WORKING stop order for that symbol.

    A restored position with no sl_order_id makes main._cancel_sl_before_exit() a no-op, so
    the next TP/EXIT places a SELL while the broker's SL-M is still live — which an Indian
    broker reads as a new SHORT and rejects with FUND LIMIT INSUFFICIENT. Recovering the id
    from the broker's own orderbook is what makes a restart safe.

    Later orders win: after a partial exit the stop is cancelled and re-placed, so the last
    working one for a symbol is the live one.
    """
    matched: dict = {}
    for order in orderbook or []:
        if not _is_working_stop(order):
            continue
        symbol = str(order.get("symbol") or "").upper()
        order_id = str(order.get("orderid") or order.get("order_id") or "")
        if symbol and order_id:
            matched[symbol] = order_id
    return matched


def _is_working_stop(order, statuses=_WORKING_STATUSES) -> bool:
    """True for an orderbook row that is a stop order still working at the broker."""
    if not isinstance(order, dict):
        return False
    order_type = str(order.get("pricetype") or order.get("price_type") or "").upper()
    if order_type not in _SL_ORDER_TYPES:
        return False
    status = str(order.get("order_status") or order.get("status") or "").lower()
    return status in statuses


#: An owned stop that has partly filled is still working for the rest (executor's
#: _LIVE_ORDER_STATUSES says the same). The untagged symbol-keyed path keeps _WORKING_STATUSES.
_OWNED_WORKING_STATUSES = (*_WORKING_STATUSES, "partially filled")


def _stop_owner(order: dict) -> str:
    """The strategy tag an orderbook row carries, upper case; "" when it carries none."""
    return str(order.get("strategy") or "").strip().upper()


def _stop_open_quantity(order: dict) -> int:
    """What the stop still covers: pending_quantity when the row gives a positive one (a
    partly filled stop), else quantity."""
    for field in ("pending_quantity", "quantity"):
        try:
            value = abs(int(float(order.get(field) or 0)))
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
    return 0


def _match_owned_sl_orders(orderbook) -> dict:
    """(SYMBOL, STRATEGY, ACTION) -> (order id, quantity) of each strategy's working stop.

    The sandbox nets every strategy on a symbol into one position, so two strategies holding
    the same symbol each have their own stop on the one netted row. A stop is owned by the
    strategy tag it carries (the same exact-tag rule as executor.protective_orders), and only
    that strategy's restored leg may take its id: a borrowed id is cancelled by the wrong
    strategy's exit and booked against the wrong leg when it fills. Rows without a tag are
    left to _match_open_sl_orders. Later orders win, as there. A partly filled stop still counts
    (_OWNED_WORKING_STATUSES), for the quantity it still covers (_stop_open_quantity).
    """
    owned: dict = {}
    for order in orderbook or []:
        if not _is_working_stop(order, _OWNED_WORKING_STATUSES):
            continue
        owner = _stop_owner(order)
        symbol = str(order.get("symbol") or "").upper()
        order_id = str(order.get("orderid") or order.get("order_id") or "")
        if not (owner and symbol and order_id):
            continue
        action = str(order.get("action") or "").upper()
        owned[(symbol, owner, action)] = (order_id, _stop_open_quantity(order))
    return owned


def _owned_stop(sl_orders: dict, symbol: str, strategy: str, exit_action: str):
    """(order id, quantity) of `strategy`'s own working exit-side stop on `symbol`, or None."""
    key = (symbol.upper(), strategy.upper())
    return sl_orders.get((*key, exit_action)) or sl_orders.get((*key, ""))


def _other_strategy_stop(sl_orders: dict, symbol: str, strategy: str, exit_action: str) -> bool:
    """True when another strategy owns a working exit-side stop on `symbol`."""
    sym, me = symbol.upper(), strategy.upper()
    return any(
        isinstance(k, tuple) and k[0] == sym and k[1] != me and k[2] in (exit_action, "")
        for k in sl_orders or {}
    )


def _prior_legs_kwargs(symbol: str, strategy: str, found: dict) -> dict:
    """What the position had done before the restart, as TrackedPosition keywords.

    Partial-leg P&L (already booked to risk), the exit labels so far, the runner stop the last
    leg left, and the entry criteria context. Only values the trades.db rows actually carry are
    set; everything else keeps the restored defaults.
    """
    from signal_engine.engine import db

    state = db.fetch_open_position_state(symbol, strategy)
    out: dict = {"realized_pnl": state["pnl"]}
    if state["sl"] > 0:
        out["sl"] = state["sl"]
    if state["exit_types"]:
        out["exit_types"] = list(state["exit_types"])
    if state["context"]:
        out["context"] = state["context"]
    return out


def _entry_time_kwarg(found: dict) -> dict:
    """The position's real entry time from its trades.db row, as a TrackedPosition keyword.

    Without it a restored position's age starts at the restart: its hold time, no-progress gates
    and the late-EXIT check (an alert sent before the restart must still match the position)
    would all measure from the wrong moment. An unreadable stamp leaves the default (now).
    """
    raw = str((found or {}).get("executed_at") or "")
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return {}
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=IST)
    return {"entry_time": stamp}


def _restore_tracker_positions(
    tracker, open_broker_positions, configured_product, sl_orders: dict = None,
    unmatched: list | None = None,
    ambiguous_symbols: set | None = None,
    unresolved: list | None = None,
    mismatched: set | None = None,
) -> int:
    """Rebuild tracker entries from trades.db so exit paths see real entry/sl/tp values.

    `sl_orders` is _recover_sl_order_ids()'s map. A leg takes the working stop its own strategy
    tag owns on the exit side (_match_owned_sl_orders). An untagged stop, keyed by symbol only,
    keeps the old rule and goes to the first leg, in a multi-leg book too. A leg with neither
    gets a blank id, which is honest - the engine simply does not know of a stop for it.
    Another strategy's stop, and the leg's own stop on the entry side, are never assigned:
    the id would be cancelled by this leg's exit and booked against this leg when it fills.
    This differs from the old code for a single leg in two cases, both now blank where the old
    code took the symbol's last working stop: the only working stop carries another tag, or
    the leg's own tagged stop is on the entry side. A blank id is re-protected by the poll
    loop's missing-stop retry.

    2026-09-24: when multiple strategies traded the same symbol today (see
    _lookup_entry_legs), this restores ONE TrackedPosition per entry leg instead of
    collapsing them into one under the broker's combined quantity. A leg without its own
    stop id is re-protected by PositionTracker._retry_missing_sl from the next poll cycle on,
    so a blank id here is temporary, not permanent.

    When several strategies entered the symbol on the broker's side but their entry
    quantities do not add up to the broker's, _resolve_ambiguous_legs decides: a strategy
    trades.db already shows closed is dropped, then each strategy's own working stop
    quantity, then a unique entry quantity equal to the broker's (the old rule). Only a
    position none of these explains is left untracked and reported in `unmatched`, never
    merged under one strategy. Its symbol is also added to `ambiguous_symbols`, so the report
    names the right cause.

    Returns the number of positions restored.
    """
    from signal_engine.engine import db

    sl_orders = sl_orders or {}
    restored = 0
    # SYMBOL -> (exit action, strategies holding a leg), for _log_orphan_owned_stops.
    held: dict = {}
    # Settled in order: MIS rows, then CNC rows (which look for an owner among the strategies
    # not yet restored), then rows of unknown product LAST. An unknown row never claims an
    # owner, so it can never take a strategy a canonical row of the same symbol needs.
    def _order(row):
        return {"MIS": 0, "CNC": 1}.get(_row_product(row), 2)

    for bp in sorted(open_broker_positions, key=_order):
        bsymbol = bp.get("symbol", "")
        if not bsymbol:
            continue
        bqty = abs(int(bp.get("quantity", 0)))
        bdir = Direction.LONG if int(bp.get("quantity", 0)) > 0 else Direction.SHORT
        bexch = bp.get("exchange", settings.exchange)
        # The broker row is authoritative for the product; settings.product is never used.
        bprod = _row_product(bp)
        if not bprod:
            # Reported once by reconcile_open_positions (_log_unknown_product_row). Never
            # tracked: no TrackedPosition with product '', so the engine manages nothing on
            # it. It stays in the pooled count and claims no owner.
            continue

        is_long = bdir == Direction.LONG
        ambiguous: list = []
        extra = {}
        if bprod == "CNC":
            extra["overnight"] = True
        taken = held.get(bsymbol.upper(), (None, set()))[1]
        if taken:
            extra["skip"] = tuple(taken)
        skipped: list = []
        if bprod:
            extra["product"] = bprod
            extra["skipped"] = skipped
        legs = _lookup_entry_legs(
            bsymbol, broker_qty=bqty, is_long=is_long, ambiguous=ambiguous, **extra
        )
        exit_action = "SELL" if is_long else "BUY"
        if ambiguous and not bprod:
            logger.critical(
                f"Tracker restore [{bsymbol}]: unknown-product row qty={int(bp.get('quantity', 0))} "
                f"could belong to several strategies ({', '.join(s for s, _ in ambiguous)}) - "
                "not tracked"
            )
            if unmatched is not None:
                unmatched.append((bsymbol, int(bp.get("quantity", 0))))
            continue
        if ambiguous:
            legs = _resolve_ambiguous_legs(bsymbol, ambiguous, bqty, sl_orders, exit_action)
            if not legs:
                logger.critical(
                    f"Tracker restore [{bsymbol}]: broker holds {int(bp.get('quantity', 0))} but "
                    f"{len(ambiguous)} strategies ({', '.join(s for s, _ in ambiguous)}) entered "
                    "it on this side today and neither their entries, their own working stops nor "
                    "a unique entry quantity explain it - not tracked rather than merged under one "
                    "strategy"
                )
                if unmatched is not None:
                    unmatched.append((bsymbol, int(bp.get("quantity", 0))))
                if unresolved is not None:
                    unresolved.append(_unresolved_entry(bp, "unattributed"))
                if ambiguous_symbols is not None:
                    ambiguous_symbols.add(bsymbol)
                continue
        if not legs:
            why = ""
            if skipped:
                why = (
                    f" Candidates skipped (row product {bprod}): "
                    + "; ".join(
                        f"{s} configured {p or 'unknown'}" for s, p in dict.fromkeys(skipped)
                    )
                    + "."
                )
            # A canonical MIS/CNC row no SE strategy owns: WARNING (the unresolved summary and
            # the RESTART line keep it visible); CRITICAL is for unknown product and mismatch.
            logger.warning(
                f"Tracker restore [{bsymbol}]: broker holds {int(bp.get('quantity', 0))} "
                f"(product {bp.get('product')!r}) but there is "
                f"no entry trade in trades.db today for it - not tracked, no time exit from the engine.{why}"
            )
            if unmatched is not None:
                unmatched.append((bsymbol, int(bp.get("quantity", 0))))
            if unresolved is not None:
                unresolved.append(_unresolved_entry(bp, "unattributed"))
            continue

        # Optional cross-check: the product of each leg's own entry order, when the orderbook
        # still has it. A disagreement is never resolved by picking one: the row is not tracked
        # as a strategy leg (unknown stays unknown), stays in the pooled count and in the
        # unresolved summary, and is reported once. Its strategies stay in the held set.
        mism = [
            (s, f.get("order_id"), sl_orders.get(f"ENTRY|{f.get('order_id')}"))
            for s, f in legs
            if sl_orders.get(f"ENTRY|{f.get('order_id')}")
            and sl_orders.get(f"ENTRY|{f.get('order_id')}") != bprod
        ]
        if mism:
            held_owners = held.setdefault(bsymbol.upper(), (exit_action, set()))[1]
            for s, _ in legs:
                held_owners.add(s.upper())
            if mismatched is not None:
                mismatched.update((bsymbol.upper(), s.upper()) for s, _, _ in mism)
            logger.critical(
                f"Tracker restore [{bsymbol}]: PRODUCT MISMATCH - broker row product {bprod} "
                f"(exchange {bexch!r}) vs entry order product: "
                + "; ".join(f"{s} order {oid} {eprod}" for s, oid, eprod in mism)
                + f"; qty {int(bp.get('quantity', 0))} - not tracked, no stop adopted, no order "
                "or cancel sent, never booked closed; check it at the broker"
            )
            if unresolved is not None:
                unresolved.append(_unresolved_entry(bp, "product mismatch"))
            continue

        recovered_sl = sl_orders.get(f"{bsymbol.upper()}|{bprod}", "") if bprod else ""
        # An unknown-product row owns nothing: its strategy is not added to the held set.
        owners = held.setdefault(bsymbol.upper(), (exit_action, set()))[1] if bprod else set()
        for i, (strategy_for_pos, found) in enumerate(legs):
            owners.add(strategy_for_pos.upper())
            if tracker.find_position(bsymbol, strategy_for_pos) is not None:
                continue

            # The leg's product is the broker row's (a disagreeing entry order was handled above).
            leg_prod = bprod

            # Single-entry case (the common one): the broker's whole netted quantity is
            # this leg's. Split case: each leg gets its OWN recorded quantity, not the
            # combined total.
            leg_qty = found["quantity"] if len(legs) > 1 else bqty
            # The leg's own tagged exit-side stop first. An untagged stop (empty tag on the
            # row) keeps the old rule: the first leg only, in a multi-leg book too. Another
            # strategy's stop, or this leg's own entry-side stop, is never taken. A leg of
            # unknown product takes no stop at all.
            own = _owned_stop(sl_orders, bsymbol, strategy_for_pos, exit_action) if leg_prod else None
            leg_sl = own[0] if own else (recovered_sl if i == 0 and leg_prod else "")
            if leg_prod and not leg_sl and _other_strategy_stop(
                sl_orders, bsymbol, strategy_for_pos, exit_action
            ):
                # _recover_sl_order_ids counted the symbol as covered by that stop.
                logger.warning(
                    f"SL recovery: no working stop order of its own for {bsymbol} "
                    f"[{strategy_for_pos}] - another strategy's stop on the symbol is not used; "
                    "the poll loop will place one."
                )

            prior = _prior_legs_kwargs(bsymbol, strategy_for_pos, found)
            tracker.register(
                TrackedPosition(
                    symbol=bsymbol,
                    strategy=strategy_for_pos,
                    exchange=bexch,
                    product=leg_prod,
                    entry_price=found["entry"],
                    quantity=leg_qty,
                    sl=prior.pop("sl", None) or found["sl"],
                    tp=found["tp"],
                    direction=bdir,
                    entry_order_id=found["order_id"],
                    sl_order_id=leg_sl,
                    # The leg's own recorded fill, not the broker's netted average: another
                    # strategy's fill on the symbol moves that average (HDFCBANK 2026-10-28
                    # restored at 678.6, EVWAP's stop fill, instead of its own 675.15).
                    fill_price=float(found.get("fill_price") or 0)
                    or float(bp.get("average_price", 0) or 0),
                    ever_seen_nonzero_qty=True,
                    sig_id=found.get("sig_id", ""),
                    # Partial legs already booked to the risk counters: remembering them keeps
                    # the closing leg priced on its own (no second count of the legs).
                    **prior,
                    **_entry_time_kwarg(found),
                )
            )
            restored += 1
            if leg_sl:
                sl_note = f" sl_order={leg_sl}"
            elif i == 0:
                sl_note = " sl_order=UNKNOWN (no working stop found in the orderbook)"
            else:
                sl_note = " sl_order=UNKNOWN (multi-leg restore — poll loop will re-protect)"
            logger.info(
                f"Tracker restored [{bsymbol}:{strategy_for_pos}]: qty={leg_qty} "
                f"entry={found['entry']} sl={found['sl']} tp={found['tp']}{sl_note}"
            )
    _log_orphan_owned_stops(sl_orders, held)
    return restored


def _log_orphan_owned_stops(sl_orders: dict, held: dict) -> None:
    """CRITICAL for a working exit-side stop whose owner tag has no restored leg on a symbol
    that does have restored legs. Such a leg gets no stop id, so the poll loop places a second
    stop while this one keeps working: if both trigger, the position can reverse."""
    for key, value in (sl_orders or {}).items():
        if not isinstance(key, tuple):
            continue
        symbol, owner, action = key
        exit_action, owners = held.get(symbol, ("", None))
        if owners and owner and owner not in owners and action in (exit_action, ""):
            logger.critical(
                f"RESTART: working stop {value[0]} on {symbol} belongs to {owner} (qty {value[1]}), "
                "which holds no restored position on it. Cancel it at the broker or check the "
                "strategy it belongs to."
            )


def _log_unknown_product_row(row: dict) -> None:
    """ONE CRITICAL for a non-flat broker row whose product is not exactly MIS or CNC.

    The row is not tracked, not cancelled, not exited: it stays in the pooled live count and
    the evidence below is all the engine keeps of it.
    """
    symbol = row.get("symbol", "")
    candidates = sorted({s for s, _ in _gather_candidate_entries(symbol, overnight=True)}) if symbol else []
    logger.critical(
        f"Tracker restore [{symbol}]: broker row quantity={int(row.get('quantity', 0))} "
        f"product={row.get('product')!r} exchange={row.get('exchange')!r} - unrecognised "
        f"product, not restored, position is NOT managed by SE (no stop, no time exit); "
        f"strategy candidates with an entry on the symbol: {candidates or 'none'}; "
        "check it at the broker"
    )


def _log_unmatched_positions(unmatched: list, ambiguous_symbols=()) -> None:
    """One log line for broker positions the restart could not match to an entry row, and one
    for those several strategies could have held (`ambiguous_symbols`).

    The entry row is written when the broker accepts the order, so an engine position should
    always match; one that does not is a manual trade or a lost record, and nothing manages it.
    """
    ambiguous = [(sym, qty) for sym, qty in unmatched or [] if sym in set(ambiguous_symbols)]
    missing = [(sym, qty) for sym, qty in unmatched or [] if sym not in set(ambiguous_symbols)]
    if missing:
        listed = ", ".join(f"{sym} {qty:+d}" for sym, qty in missing)
        logger.warning(
            f"RESTART: broker positions with no entry trade in trades.db today: {listed}. "
            "The engine does not track them (no stop management, no time exit). Check the broker now."
        )
    if ambiguous:
        listed = ", ".join(f"{sym} {qty:+d}" for sym, qty in ambiguous)
        # Each row already logged its own CRITICAL (the several-strategies line): this only
        # aggregates, so a row is never CRITICAL twice.
        logger.warning(
            f"RESTART: broker positions several strategies could hold, not told apart: {listed}. "
            "The engine does not track them (no stop management, no time exit). Check the broker now."
        )


def _fits_product(strategy: str, product: str, skipped: list | None) -> bool:
    """True when `strategy` is configured for `product` (or no row product is being matched).

    A broker row of product P belongs only to a strategy whose resolved product is P. A
    strategy that does not fit is recorded in `skipped` as (strategy, its product).
    """
    if not product:
        return True
    configured = resolved_product(settings, strategy)
    if configured == product:
        return True
    if skipped is not None:
        skipped.append((strategy, configured))
    return False


def _gather_candidate_entries(
    bsymbol: str, overnight: bool = False, skip=(), product: str = "", skipped: list | None = None
) -> list:
    """Today's most recent SUCCESS entry row for every known strategy that traded `bsymbol`.

    Returns a list of (strategy, row) tuples, one per strategy with a matching row — shared
    by _lookup_entry_trade (single best match) and _lookup_entry_legs (multi-leg restore).

    With `overnight`, when today holds no candidate at all, the most recent still-open entry of
    each strategy on the symbol from an earlier day is used instead (an overnight CNC
    position; the caller decides whether that evidence is unique). `skip` names strategies
    already restored on this symbol from another broker row. With `product`, only a strategy
    configured for that product is a candidate (see _fits_product); the others are listed in
    `skipped`.
    """
    candidates = []
    for any_day in (False, True) if overnight else (False,):
        seen = {str(s).upper() for s in skip}
        for strategy in ["ORB", *settings.strategy_profiles.keys()]:
            key = strategy.upper()
            if key in seen:
                continue
            seen.add(key)
            row = (
                fetch_last_entry_trade(bsymbol, strategy, any_day=True)
                if any_day
                else fetch_last_entry_trade(bsymbol, strategy)
            )
            if row is not None and _fits_product(strategy, product, skipped):
                candidates.append((strategy, row))
        if candidates:
            break
    return candidates


# A TIMEOUT entry row is never matched to a broker position by net quantity: ownership of an
# unconfirmed entry is not reconstructed from broker rows (the former _unconfirmed_entry_legs
# adopted it on side + exact quantity, NTPC 2026-10-15). Unresolved entries are durable holds
# (trades.context.timeout_hold, restored below) that the operator reconciles.


def _restore_entry_holds(risk_engine) -> list:
    """Restore unresolved late-entry holds from their TIMEOUT rows (ANY date); never adopts.

    Only rows carrying context.timeout_hold with no resolution are restored; a legacy TIMEOUT row
    without the key is not. Each hold gets its slot reserved (dated, so a carried hold does not use
    the new day's trades-per-day cap), its direction claim and its registry entry, and a CRITICAL.
    """
    from datetime import datetime as _dt
    from types import SimpleNamespace

    from signal_engine.engine import db
    from signal_engine.engine.models import Direction

    restored = []
    for hold in db.fetch_unresolved_timeout_holds():
        try:
            strategy, symbol = hold["strategy"], hold["symbol"]
            if order_reconcile.get_uncertain(strategy, symbol) is not None:
                continue
            since = _dt.fromisoformat(hold["since"])
            state = hold.get("state") or order_reconcile.UNRESOLVED
            if state == order_reconcile.WATCHED:
                state = order_reconcile.UNRESOLVED  # the watch is over after a restart: no deadline
            pending = order_reconcile.UncertainOrder(
                strategy=strategy, symbol=symbol, action=hold["side"], quantity=int(hold["quantity"]),
                since=since, kind="ENTRY", state=state, row_id=hold["row_id"],
                exchange=str(hold.get("exchange") or ""), product=str(hold.get("product") or ""),
                evidence=str(hold.get("evidence") or ""),
            )
        except (KeyError, TypeError, ValueError):
            logger.critical(f"Entry hold row {hold.get('row_id')} is unreadable and was NOT restored: {hold}")
            continue
        order_reconcile.mark_uncertain(pending)
        token = order_reconcile.watch_token(strategy, symbol)
        risk_engine.reserve_entry(token, strategy, symbol, since=since.date())
        try:
            from signal_engine.engine import main as _main

            direction = Direction(hold.get("direction") or ("LONG" if pending.action == "BUY" else "SHORT"))
            _main._claim_direction_slot(
                token, SimpleNamespace(strategy=strategy, symbol=symbol, direction=direction)
            )
        except Exception:  # noqa: BLE001 - the claim only matters for capped strategies
            logger.exception("restoring the direction claim of an entry hold failed")
        restored.append(pending)
    _readd_hold_registry()
    for p in restored:
        logger.critical(
            f"ENTRY HOLD RESTORED: strategy={p.strategy} symbol={p.symbol} exchange={p.exchange} "
            f"side={p.action} qty={p.quantity} state={p.state} since={p.since.isoformat()} "
            f"row_id={p.row_id} evidence={p.evidence or 'none'}; no new entry on this instrument "
            "until reconciled (python -m signal_engine.intake.ingest_outbox --resolve-entry ROW_ID ...)"
        )
    return restored


def _readd_hold_registry() -> None:
    """Put every held entry's (symbol, exchange) in the unresolved registry (it is rebuilt each run)."""
    for hold in order_reconcile.entry_holds():
        UNRESOLVED_BROKER_IDENTITIES.add(unresolved_identity_key(hold.symbol, hold.exchange))


def _lookup_entry_trade(
    bsymbol: str, broker_qty: int = 0, is_long: bool = True, skip=(),
    product: str = "", skipped: list | None = None,
):
    """Find today's SINGLE best-matching entry trade for a symbol.

    Returns (trade_row_or_None, strategy_name). This used to try "ORB" first and then
    settings.strategy_profiles in DICT ORDER, taking the first hit — so a symbol traded by
    two strategies today was attributed to whichever happened to be checked first, and the
    restored position carried the wrong strategy's entry/SL/TP into every later exit
    decision. Now every candidate row is collected and scored against what the BROKER
    actually reports:

      1. quantity and direction both match  - unambiguous, take it
      2. direction matches                  - the side is right, the size may be a partial
      3. otherwise                          - most recent executed_at wins

    Ties inside a tier are broken by executed_at, latest first.

    Callers restoring a position for real should use _lookup_entry_legs instead — this
    single-result form is what it falls back to when a clean multi-leg split isn't possible,
    and is kept directly callable for its own coverage.
    """
    extra = {"skip": skip} if skip else {}
    if product:
        extra.update(product=product, skipped=skipped)
    candidates = _gather_candidate_entries(bsymbol, **extra)
    if not candidates:
        return None, "ORB"

    wanted_direction = "LONG" if is_long else "SHORT"

    def _sort_key(item):
        _strategy, row = item
        direction_ok = _direction_name(row.get("direction")) == wanted_direction
        qty_ok = broker_qty > 0 and int(row.get("quantity", 0) or 0) == int(broker_qty)
        tier = 0 if (direction_ok and qty_ok) else (1 if direction_ok else 2)
        return (tier, _invert_timestamp(row.get("executed_at")))

    strategy, row = min(candidates, key=_sort_key)
    if len(candidates) > 1:
        logger.info(
            f"Tracker restore [{bsymbol}]: {len(candidates)} strategies traded this symbol "
            f"today ({', '.join(s for s, _ in candidates)}) - attributed to {strategy} "
            f"(broker qty={broker_qty}, side={wanted_direction})"
        )
    return row, strategy


def _lookup_entry_legs(
    bsymbol: str, broker_qty: int = 0, is_long: bool = True, ambiguous: list | None = None,
    overnight: bool = False, skip=(), product: str = "", skipped: list | None = None,
) -> list:
    """Find today's entry trade(s) for a symbol, split per strategy leg when the broker
    position is really the sum of several.

    Returns a list of (strategy, row) tuples — one element in the common case, several when
    multiple strategies each entered this symbol today, in the SAME direction as the broker
    currently holds, with their own quantities summing EXACTLY to the broker's current
    netted quantity. Anything less clean (a partial fill, a manually adjusted broker
    quantity, three-or-more-way ambiguity) falls back to _lookup_entry_trade's single
    best-match behaviour, unchanged — a clean split should never be guessed at.

    2026-09-24: _restore_tracker_positions used to call _lookup_entry_trade directly and
    collapse a same-symbol multi-strategy day into ONE TrackedPosition holding the broker's
    combined quantity under a single arbitrarily-chosen entry. When that merged position
    later closed (a mass restart-triggered exit batch, in the incident that found this),
    exactly one trades.db exit row was written — for the chosen entry's full combined
    quantity — permanently orphaning every other entry's own exit. Confirmed for 7 symbols
    that day (APLAPOLLO, ASIANPAINT, BAJFINANCE, HINDZINC, ICICIPRULI, JIOFIN, PRESTIGE),
    each with exactly two entries (BREAKINGTRADE + BREAKINGTRADE-WATCHLIST) whose quantities
    summed exactly to the broker's reported total.
    """
    extra = {"skip": skip} if skip else {}
    if product:
        # The row's product must equal the candidate strategy's configured product.
        extra.update(product=product, skipped=skipped)
    candidates = _gather_candidate_entries(bsymbol, **extra)
    earlier = False
    if not candidates and overnight:
        candidates = _gather_candidate_entries(bsymbol, overnight=True, **extra)
        earlier = bool(candidates)
    if not candidates:
        return []  # a TIMEOUT row is never adopted from the broker's net quantity

    wanted_direction = "LONG" if is_long else "SHORT"
    if earlier:
        # Previous-day evidence (only gathered for an overnight CNC row, when today has none):
        # attributed only when it is the one candidate, on the broker's side, with the broker's
        # exact quantity, which must equal the ENTRY quantity of that row. A partly exited
        # overnight leg is therefore not restored (unattributed with CRITICAL), and there is
        # no age limit on the entry row.
        if (
            len(candidates) == 1
            and _direction_name(candidates[0][1].get("direction")) == wanted_direction
            and int(candidates[0][1].get("quantity", 0) or 0) == int(broker_qty)
        ):
            logger.info(
                f"Tracker restore [{bsymbol}]: overnight CNC position attributed to "
                f"{candidates[0][0]} from its still-open entry of "
                f"{candidates[0][1].get('executed_at')} (qty {broker_qty})"
            )
            return candidates
        logger.warning(
            f"Tracker restore [{bsymbol}]: overnight CNC position qty={broker_qty} "
            f"side={wanted_direction} cannot be attributed uniquely - candidates: "
            f"{[(s, r.get('quantity'), _direction_name(r.get('direction'))) for s, r in candidates]}"
            " - left unattributed, no stop or exit action from the engine"
        )
        return []
    same_direction = [
        (s, r) for s, r in candidates if _direction_name(r.get("direction")) == wanted_direction
    ]
    if (
        len(same_direction) > 1
        and broker_qty > 0
        and sum(int(r.get("quantity", 0) or 0) for _, r in same_direction) == broker_qty
    ):
        logger.info(
            f"Tracker restore [{bsymbol}]: {len(same_direction)} strategies traded this "
            f"symbol today ({', '.join(s for s, _ in same_direction)}), quantities sum "
            f"exactly to the broker's {broker_qty} - restoring one position per entry "
            "instead of merging them"
        )
        # Oldest first: an arbitrary but stable and deterministic choice for which leg is
        # "first" (and so gets an untagged recovered sl_order_id, if any - see caller).
        return sorted(same_direction, key=lambda item: item[1].get("executed_at") or "")

    if len(same_direction) > 1 and ambiguous is not None:
        # Several strategies on this side and no exact split: the caller decides
        # (_resolve_ambiguous_legs); merging under the single best match below would give one
        # strategy the others' shares.
        ambiguous.extend(sorted(same_direction, key=lambda item: item[1].get("executed_at") or ""))
    row, strategy = _lookup_entry_trade(bsymbol, broker_qty=broker_qty, is_long=is_long, **extra)
    return [(strategy, row)] if row is not None else []


def _split_by_owned_stops(
    bsymbol: str, candidates: list, broker_qty: int, sl_orders: dict, exit_action: str
) -> list:
    """Split an ambiguous broker position by each strategy's own working stop quantity.

    `candidates` are the strategies that entered `bsymbol` today on the broker's side, oldest
    first. A strategy with an own working exit-side stop is taken to hold that stop's quantity
    (a stop is re-placed for the remaining quantity after a partial exit); a strategy with no
    stop of its own is taken as closed. The split is used only when those quantities add up
    exactly to the broker's; otherwise [] (_resolve_ambiguous_legs tries the next rule).
    """
    legs = []
    for strategy, row in candidates:
        own = _owned_stop(sl_orders or {}, bsymbol, strategy, exit_action)
        if own and own[1] > 0:
            legs.append((strategy, dict(row, quantity=own[1])))
    if legs and sum(r["quantity"] for _, r in legs) == broker_qty:
        split = ", ".join(f"{s}={r['quantity']}" for s, r in legs)
        logger.info(
            f"Tracker restore [{bsymbol}]: entries of {', '.join(s for s, _ in candidates)} do "
            f"not add up to the broker's {broker_qty}; their own working stops do - restoring {split}"
        )
        return legs
    return []


def _resolve_ambiguous_legs(
    bsymbol: str, candidates: list, broker_qty: int, sl_orders: dict, exit_action: str
) -> list:
    """The legs of a broker position that several same-side strategies' entries do not add up to.

    fetch_last_entry_trade returns a strategy's last entry today even when that entry has since
    been closed, so a closed twin is still a candidate here. In order:

    1. A candidate trades.db shows closed (a later EXIT row, db.fetch_all_open_positions) is
       dropped. When trades.db shows none of them open, nothing is dropped: that view cannot
       tell which one holds the position.
    2. One candidate left: it holds the broker's whole position (the caller restores it at the
       broker quantity).
    2b. After a drop, the remaining candidates' entry quantities add up exactly to the
       broker's: one leg each, oldest first (the split _lookup_entry_legs makes).
    3. Each candidate's own working stop quantity, when those add up exactly
       (_split_by_owned_stops).
    4. The old rule: exactly one candidate whose entry quantity equals the broker's. This also
       runs when own stops exist but did not add up in step 3 (a stale stop quantity); the
       caller still gives each leg only its own stop.

    Returns [] for genuine ambiguity; the caller leaves the position untracked and flags it.
    """
    from signal_engine.engine import db

    open_keys = {
        (str(p.get("strategy", "")).upper(), str(p.get("symbol", "")).upper())
        for p in db.fetch_all_open_positions()
    }
    live = [(s, r) for s, r in candidates if (s.upper(), bsymbol.upper()) in open_keys]
    if live and len(live) < len(candidates):
        live_names = {s for s, _ in live}
        logger.info(
            f"Tracker restore [{bsymbol}]: "
            f"{', '.join(s for s, _ in candidates if s not in live_names)} already closed in "
            "trades.db today - not a candidate for the broker's position"
        )
        candidates = live
        if len(live) > 1 and sum(int(r.get("quantity", 0) or 0) for _, r in live) == broker_qty:
            logger.info(
                f"Tracker restore [{bsymbol}]: entries of {', '.join(s for s, _ in live)} add up "
                f"to the broker's {broker_qty} - restoring one position per entry"
            )
            return sorted(live, key=lambda item: item[1].get("executed_at") or "")
    if len(candidates) == 1:
        return candidates
    legs = _split_by_owned_stops(bsymbol, candidates, broker_qty, sl_orders, exit_action)
    if legs:
        return legs
    exact = [(s, r) for s, r in candidates if int(r.get("quantity", 0) or 0) == broker_qty]
    if len(exact) == 1:
        logger.info(
            f"Tracker restore [{bsymbol}]: own stops do not explain it; only "
            f"{exact[0][0]}'s entry matches the broker's {broker_qty} - restoring it"
        )
        return exact
    return []


def _direction_name(direction) -> str:
    """"LONG"/"SHORT" for a Direction member or a plain string.

    fetch_last_entry_trade returns a Direction, and str() of a (str, Enum) member is
    "Direction.LONG" on Python 3.11+, so comparing str(direction) never matched a side.
    """
    if isinstance(direction, Direction):
        return direction.value
    return str(direction or "").upper()


def _invert_timestamp(executed_at) -> tuple:
    """Sort key that puts the LATEST executed_at first under an ascending sort.

    A missing timestamp sorts last rather than first — an undated row is the weakest
    evidence available, not the strongest.
    """
    if not executed_at:
        return (1, "")
    return (
        0,
        "".join(chr(0x10FFFF - ord(c)) if ord(c) < 0x10FFFF else c for c in str(executed_at)),
    )


# ---------------------------------------------------------------------------
# Engine lifecycle
# ---------------------------------------------------------------------------


async def runner_config_ok() -> bool:
    """Refuse to start when the runner's signal sources are inconsistent.

    Two active sources for one strategy means duplicate orders, and a python source with the
    runner disabled means nothing generates signals while Pine alerts are dropped. Runs whether
    or not the runner is enabled, so a bad config is caught before any signal is accepted.
    """
    from signal_engine.engine.strategies import REGISTRY

    try:
        single_source.check_consistency(settings.runner, REGISTRY.keys())
    except single_source.SingleSourceError as exc:
        logger.critical(f"Runner configuration inconsistent, refusing to start: {exc}")
        return False
    single_source.log_active_sources(settings.runner)
    return await _check_runner_against_spec()


async def _check_runner_against_spec() -> bool:
    """Refuse to start when config.yaml disagrees with the frozen BREAKOUT specification.

    A value held in both places (time exit, per-direction cap, exit plan, exit owner, paper limits) is a
    rule that can drift, so a difference is a start-up failure, never a warning.
    """
    from signal_engine.pipeline.service import SPEC_BOUND_TAGS
    from signal_engine.strategy_core import strategy_spec

    # Only the strategies built from the frozen BREAKOUT spec are checked against it.
    tags = [
        t
        for t, e in settings.runner.strategies.items()
        if e.signal_source == "python" and t in SPEC_BOUND_TAGS
    ]
    if not tags:
        return True
    try:
        spec = strategy_spec.load_spec()
    except strategy_spec.SpecError as exc:
        logger.critical(f"Strategy specification unreadable, refusing to start: {exc}")
        return False
    time_exit = (settings.time_exit_hour, settings.time_exit_minute)
    problems = [
        p
        for tag in tags
        for p in strategy_spec.check_runner(spec, tag, settings.runner.strategies[tag], time_exit)
    ]
    if problems:
        summary = f"config differs from {spec.id} {spec.version}: " + "; ".join(problems)
        logger.critical(f"Refusing to start: {summary}")
        return False
    return True


async def _start_runner_service(tracker, trade_mode: str, dispatch_signal):
    """Launch the Python signal runner when enabled. None when disabled or it could not start.

    A failure here never stops the engine: Pine alerts and the tracker keep working, and the
    reason is logged at critical level (service.start fails closed).
    """
    try:
        return await service.start(
            settings.runner,
            dispatch=dispatch_signal,
            tracker=tracker,
            trade_mode=trade_mode,
            time_exit=(settings.time_exit_hour, settings.time_exit_minute),
            halted=mode_guard.is_halted,
            exits_halted=mode_guard.mode_halted,
            stale_limit_s=settings.stale_signal_seconds,
            product=settings.product,
        )
    except (service.RunnerStartError, single_source.SingleSourceError):
        logger.exception("Python signal runner could not start")
        return None
    except Exception:  # noqa: BLE001 - a database or warm-up error must never abort the engine
        logger.exception("Python signal runner could not start (unexpected error)")
        return None


def start_engine(risk_engine, tracker, handle_message, dispatch_signal=None) -> None:
    """Run the engine event loop until shutdown."""
    try:
        asyncio.run(_run_engine(risk_engine, tracker, handle_message, dispatch_signal))
    except KeyboardInterrupt:
        logger.info("Signal Engine interrupted")
        sys.exit(0)


#: A mode read that fails (OpenAlgo still starting, a blip) is retried before startup gives up.
_MODE_RETRY_ATTEMPTS = 5
_MODE_RETRY_SPACING_S = 2.0
#: Total wait for order pipelines still running when the engine shuts down.
_SHUTDOWN_DRAIN_S = 20


async def _confirm_trading_mode():
    """(mode_str, is_analyze) once OpenAlgo gives a definite live or analyze answer, else None.

    fetch_trading_mode returns ("unknown", False) on any error. Reading only the boolean made
    that mean live. Never default to live: an unreadable mode aborts startup instead.
    """
    mode_str, is_analyze = await fetch_trading_mode()
    attempts = 0
    while mode_str not in ("live", "analyze") and attempts < _MODE_RETRY_ATTEMPTS:
        attempts += 1
        logger.warning(
            f"OpenAlgo trading mode not confirmed (got {mode_str!r}); "
            f"retry {attempts}/{_MODE_RETRY_ATTEMPTS}"
        )
        await asyncio.sleep(_MODE_RETRY_SPACING_S)
        mode_str, is_analyze = await fetch_trading_mode()
    if mode_str in ("live", "analyze"):
        return mode_str, is_analyze
    logger.critical(
        "Startup aborted: could not confirm whether OpenAlgo is in live or sandbox mode "
        f"after {_MODE_RETRY_ATTEMPTS} retries; not defaulting to live. Check that OpenAlgo is "
        "running, then start the engine again."
    )
    return None


def _background_task_ended(name: str, alert_text: str, stopping: asyncio.Event):
    """Done-callback for a task that must run for the whole session.

    An exception, or a normal end while the engine is not stopping, is logged at CRITICAL with
    `alert_text` (what the trader must do). A cancellation, or a normal end during shutdown, is
    silent.
    """

    def _callback(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None and stopping.is_set():
            return
        if exc is not None:
            logger.opt(exception=exc).critical(f"{name} task stopped with an error: {exc}. {alert_text}")
        else:
            logger.critical(f"{name} task ended while the engine is still running. {alert_text}")

    return _callback


async def _run_engine(risk_engine, tracker, handle_message, dispatch_signal=None) -> None:
    loop = asyncio.get_running_loop()
    shutdown_event = asyncio.Event()

    def _signal_handler():
        logger.info("Shutdown signal received, stopping gracefully...")
        shutdown_event.set()

    for sig in (signal_module.SIGINT, signal_module.SIGTERM):
        loop.add_signal_handler(sig, _signal_handler)

    startup_report = await run_startup_health_checks()
    if startup_report is None:
        shutdown_event.set()
        return

    if not await runner_config_ok():
        shutdown_event.set()
        return

    confirmed = await _confirm_trading_mode()
    if confirmed is None:
        shutdown_event.set()
        sys.exit(1)  # non-zero: the engine did not start and must not look like a clean stop
    mode_str, is_analyze = confirmed
    if is_analyze:
        logger.info("Trading mode: ANALYZE (sandbox capital)")
    else:
        logger.info("Trading mode: LIVE (broker capital)")

    # risk_engine was built at import, before the mode could be known, so it defaults to
    # "live". Correct it here -- BEFORE reconcile and before any signal -- so the mode's own
    # limits apply and its losses land in the mode's own risk_store row.
    trade_mode = "analyze" if is_analyze else "live"
    apply_trade_mode(risk_engine, trade_mode)
    # Arm the guard against this phase. The tracker's poll loop re-checks OpenAlgo from here
    # on and halts new entries if the mode changes underneath a session configured for the
    # old one — see mode_guard's module docstring for what diverges when it does.
    mode_guard.set_startup_phase(trade_mode)
    # Stamp every trades.db row with the mode that produced it, so a paper week and a live
    # week never have to be told apart by date.
    set_trade_mode(trade_mode)
    # Same distinction, for the log files - see logger_setup.set_mode()'s docstring.
    set_log_mode(trade_mode)

    await reconcile_open_positions(risk_engine, tracker)

    # Log risk state summary (restored counters + config)
    startup_capital = await fetch_available_capital()
    if startup_capital > 0:
        risk_engine.log_startup_summary(startup_capital)
    # One greppable block ("EFFECTIVE LIMITS") of every limit this mode will enforce.
    # Logging only: a failure here must never stop the engine from starting.
    try:
        log_effective_limits(risk_engine, trade_mode, startup_capital)
    except Exception:  # noqa: BLE001
        logger.exception("EFFECTIVE LIMITS: could not log the effective limits")

    stopping = asyncio.Event()  # set once the shutdown sequence begins
    tracker_task = asyncio.create_task(tracker.start())
    tracker_task.add_done_callback(
        _background_task_ended(
            "Position tracker",
            "Position tracker stopped unexpectedly. Restart the engine; open positions are "
            "protected only by their broker stop-loss orders.",
            stopping,
        )
    )
    time_exit_scheduler, time_exit_task = _start_time_exit_scheduler(tracker)
    if time_exit_task is not None:
        time_exit_task.add_done_callback(
            _background_task_ended(
                "Time exit scheduler",
                "The time exit scheduler stopped unexpectedly. Restart the engine; positions "
                "will not be squared off at the exit time and are protected only by their "
                "broker stop-loss orders.",
                stopping,
            )
        )
    runner_service = await _start_runner_service(tracker, trade_mode, dispatch_signal)

    try:
        await _serve_until_shutdown(handle_message, shutdown_event)
    finally:
        stopping.set()
        if runner_service is not None:
            runner_service.cancel()
        # New work has stopped (the listener is cancelled, the runner is cancelled). Let order
        # pipelines already running finish BEFORE the tracker stops, and keep the tracker
        # polling meanwhile. Runner dispatches are shielded and tracked in the same set.
        try:
            await drain_inflight(_SHUTDOWN_DRAIN_S)
        except Exception:  # noqa: BLE001 - never skip the rest of the shutdown
            logger.exception("Shutdown: waiting for in-flight order pipelines failed")
        tracker.stop()
        tracker_task.cancel()
        if time_exit_task is not None:
            time_exit_scheduler.stop()
            time_exit_task.cancel()
        await _close_resources(risk_engine, runner_service)
        logger.info("Signal Engine stopped")


async def _close_resources(risk_engine, runner_service=None) -> None:
    """Release the process's long-lived handles on the way out.

    All three are shared singletons rather than per-call objects (that is the point - see
    api_client._get_client and db._get_connection), so nothing reclaims them until the
    process exits. Closing them explicitly keeps a deliberate shutdown clean and makes the
    ownership obvious; each is best-effort because a failure here must not mask whatever
    actually stopped the engine.
    """
    from signal_engine.engine import api_client, db

    try:
        await api_client.close_client()
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Shutdown: could not close the HTTP client: {e}")

    try:
        db.reset_connection()
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Shutdown: could not close trades.db: {e}")

    if runner_service is not None:
        try:
            runner_service.close()
        except Exception as e:  # noqa: BLE001
            logger.debug(f"Shutdown: could not close the runner state store: {e}")

    store = getattr(risk_engine, "_store", None)
    if store is not None and hasattr(store, "close"):
        try:
            store.close()
        except Exception as e:  # noqa: BLE001
            logger.debug(f"Shutdown: could not close risk.db: {e}")


def _start_time_exit_scheduler(tracker):
    """Start the square-off scheduler if enabled. Returns (scheduler, task) or (None, None)."""
    if not settings.time_exit_enabled:
        return None, None
    profiles = getattr(settings, "strategy_profiles", None)
    scheduler = TimeExitScheduler(
        tracker, settings.time_exit_hour, settings.time_exit_minute,
        overrides={
            tag: eod_time_for(settings, tag)
            for tag, prof in (profiles if isinstance(profiles, dict) else {}).items()
            if "time_exit_hour" in prof or "time_exit_minute" in prof
        },
    )
    task = asyncio.create_task(scheduler.start())
    logger.info(
        f"Time exit enabled: {settings.time_exit_hour:02d}:{settings.time_exit_minute:02d} IST"
    )
    return scheduler, task


async def _serve_until_shutdown(handle_message, shutdown_event) -> None:
    """Run until a shutdown signal arrives — NOT until the Telegram listener stops.

    A listener that exhausts its reconnect budget used to end the session: this function
    returned, and _run_engine()'s finally block stopped the tracker and the time-exit
    scheduler with it. On 2026-09-08 that happened sixteen times between 11:15 and 11:39
    IST, each time leaving open positions with no close detection, no no-progress gate and
    no 14:45 square-off (see logs/errors_2026-09-08.jsonl and listener.py's flood-wait
    handling).

    Losing the signal feed is bad; abandoning open risk because the signal feed died is
    worse. A dead listener now degrades the session to "manage what is already open, accept
    no new signals" and says so loudly, and only an actual shutdown signal ends it.
    """
    listener_task = asyncio.create_task(start_listener(handle_message))
    # BreakingTrade signals arrive through the database outbox, not Telegram. The drain runs
    # beside the listener and is cancelled with it (see ingest_outbox.py).
    outbox_task = ingest_outbox.start(handle_message)
    shutdown_task = asyncio.create_task(shutdown_event.wait())

    done, _ = await asyncio.wait(
        [listener_task, shutdown_task], return_when=asyncio.FIRST_COMPLETED
    )

    if listener_task in done and not shutdown_event.is_set():
        await _enter_degraded_mode()
        await shutdown_task

    for task in (listener_task, shutdown_task, outbox_task):
        if not task.done():
            task.cancel()


async def _enter_degraded_mode() -> None:
    """Log that no further signals will arrive, and block new entries.

    Open positions keep their tracker, their stop-losses and their time exit. What stops is
    NEW risk: with no signal feed the engine cannot see a TP or EXIT alert either, so taking
    a fresh position would mean opening something it has no way to be told to close.
    """
    reason = (
        "Telegram listener stopped (persistent FLOOD_WAIT throttle) - NO NEW SIGNALS will be received. "
        "Open positions keep their stop-loss, no-progress gates and time exit; new entries "
        "are blocked. Restart the stack to restore the feed."
    )
    logger.critical(f"DEGRADED MODE: {reason}")
    mode_guard.halt(reason)
