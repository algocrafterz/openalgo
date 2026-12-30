"""Position tracker — polls OpenAlgo to detect closed positions and update risk counters."""

import asyncio
import os
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from types import SimpleNamespace

from loguru import logger

from signal_engine.engine import db, order_reconcile
from signal_engine.engine.api_client import (
    cancel_order,
    fetch_net_position,
    fetch_order_detail,
    fetch_order_fill_price,
    fetch_order_status,
    fetch_orderbook,
    fetch_positionbook,
    fetch_realised_pnl,
    find_recent_complete_order_id,
)
from signal_engine.common.config import no_progress_applies, no_progress_main_gate_applies
from signal_engine.common.config import settings as _cfg
from signal_engine.engine.executor import (
    _EPISODE_START,
    _LAST_UNKNOWN_SEND,
    _PENDING_DUPLICATE_STOPS,
    _SCAN_BEFORE_CLEAR,
    _UNCONFIRMED_SL,
    HOLD_MESSAGE,
    UNRESOLVED_BROKER_IDENTITIES,
    UNRESOLVED_MANUAL_KEYS,
    UNRESOLVED_STARTUP_KEYS,
    PositionStop,
    adopt_resting_stop,
    adopted_stop_level,
    build_exit_order,
    cancel_live_protective_orders,
    escalations,
    flag_duplicate_stop_groups,
    is_mis_eod_leg,
    log_unknown_product_once,
    place_sl_order,
    resolve_pending_duplicate_stops,
    resolve_stray_stops,
    retire_episode,
    round_to_tick,
    route_refusal,
    stray_watch_keys,
    unresolved_identity_key,
)
from signal_engine.engine.models import Direction, OrderStatus
from signal_engine.engine.risk import RiskEngine
from signal_engine.common.timeutils import IST


def _stop_key(pos) -> tuple:
    """The executor's (strategy, symbol, action) key of a position's protective stop."""
    action = "SELL" if pos.direction == Direction.LONG else "BUY"
    return (str(pos.strategy).upper(), str(pos.symbol).upper(), action)


def _dedupe_breakingtrade_overlap(records: list) -> list:
    """Drop BREAKINGTRADE-WATCHLIST records for any symbol BREAKINGTRADE also traded today.

    BREAKINGTRADE and BREAKINGTRADE-WATCHLIST collide by design (same scanner, same
    daily-changing universe — see config.yaml's duplicate_window_seconds comment), and the
    broker nets positions by (symbol, exchange, product) alone, with no strategy dimension
    (sandbox.position_manager.get_position_for_symbol takes no strategy argument). So when
    both fire on the same symbol the same day, it is really ONE broker position that two
    engine legs each computed an independent, unblended P&L for — not two positions. That
    produced the 2026-09-15 reconciliation mismatch (engine -1,573.43 vs broker -1,127.04).
    For reporting, BREAKINGTRADE is the confirmed signal and owns that symbol's P&L; the
    watchlist leg is dropped so it is not double-counted. A symbol only WATCHLIST traded
    (no BREAKINGTRADE entry that day) is untouched.

    This only changes what the day summary / per-strategy reports show — it does not change
    what orders get placed, and reconcile.py's engine-vs-broker canary deliberately keeps
    reading the full, undeduped trades.db so it still catches every real close.
    """
    confirmed_symbols = {r.symbol.upper() for r in records if r.strategy.upper() == "BREAKINGTRADE"}
    return [
        r
        for r in records
        if not (
            r.strategy.upper() in _BREAKINGTRADE_SECONDARY
            and r.symbol.upper() in confirmed_symbols
        )
    ]


#: Strategies that share BREAKINGTRADE's scanner and so its symbols (see
#: _dedupe_breakingtrade_overlap). BREAKINGTRADE-RI joined 2026-10-28; its own per-trade P&L
#: stays in trades.db, which is what analysis/breakingtrade/shadow.py compares.
_BREAKINGTRADE_SECONDARY = {"BREAKINGTRADE-WATCHLIST", "BREAKINGTRADE-RI"}


def leg_pnl(direction, entry_fill: float, exit_fill: float, qty: int) -> float:
    """Gross P&L of one exit leg from the two confirmed fill prices."""
    move = exit_fill - entry_fill if direction == Direction.LONG else entry_fill - exit_fill
    return move * qty


def _compute_r(total_pnl: float, qty: int, entry: float, sl: float) -> float | None:
    """Compute R-multiple: total_pnl divided by initial 1R risk for the position."""
    risk_per_share = abs(entry - sl)
    if risk_per_share == 0 or qty == 0:
        return None
    return total_pnl / (qty * risk_per_share)


# Guard 2 verdicts for an unconfirmed entry fill.
_FILL_PROCEED = "proceed"  # order traded (or is proven filled) — book the close
_FILL_WAIT = "wait"  # status still unresolved — retry on the next poll
_FILL_ORPHANED = "orphaned"  # order never traded — slot released, no trade recorded

#: A position with no position-book row and no executed closing order: alert after this many
#: consecutive polls, then at most this often while it lasts.
_ABSENT_ALERT_POLLS = 6
_ABSENT_ALERT_REPEAT_S = 600.0

#: How often the stand-down after a mode change repeats its CRITICAL log.
_STANDDOWN_LOG_INTERVAL_S = 300.0


def _poll_close_exit_types(exit_types: list, claimed: str = "", closer: str = "SL") -> list:
    """Labels for a close the poll found on the broker: the stop, unless another path claimed it.

    `claimed` is the label of a full exit that was sent but timed out (TrackedPosition.claimed_exit):
    its order filled, so the close is that exit's, not the stop's (ADANIENT and JSWENERGY
    2026-10-30 were TRAILING_STOP exits booked as "SL").

    Only assume an SL hit when no other path has already claimed this exit: a no-progress market
    exit tags NO-PROGRESS before the close is detected (all four of 2026-09-11's closes were
    no-progress exits reported as "SL"). A TP label is not a claim: it is a completed partial leg
    (main._finalize_partial_exit), so the remainder's close is still the stop's (2026-10-06
    RELIANCE ORB was booked "Closed by tracker (TP1)" after its stop closed the second half).

    `closer` is the label of the order that filled, from _closing_label(). It defaults to "SL" so
    a close nothing can identify is booked as before.
    """
    labels = list(exit_types or [])
    if claimed:
        return labels + [claimed]
    if not labels or labels[-1].upper().startswith("TP"):
        labels.append(closer or "SL")
    return labels


def _break_even_base(pos) -> float:
    """Break-even reference price: the actual fill when known, else the signal entry."""
    return pos.fill_price if pos.fill_price > 0 else pos.entry_price


def _ladder_owns_exits(_settings, strategy: str) -> bool:
    """True when the runner (the shared Ladder or the strategy's trailing driver) owns the exits.

    The backtest never models no-progress, loss-cut or profit-lock, so a strategy whose exits
    are owned by the runner must not have the tracker add exits the backtest never scored.
    """
    from signal_engine.common.config import RUNNER_EXIT_OWNERS

    entry = _settings.runner.strategies.get(strategy.upper())
    return entry is not None and entry.exit_owner in RUNNER_EXIT_OWNERS


def _profit_lock_price(pos, ltp: float, base_entry: float, lock_ratio: float) -> float:
    """Stop price for a stalled position — break-even, or a locked fraction of open profit."""
    in_profit = (pos.direction == Direction.LONG and ltp > base_entry) or (
        pos.direction != Direction.LONG and ltp < base_entry
    )
    if lock_ratio <= 0 or not in_profit:
        return base_entry
    unrealized = abs(ltp - base_entry)
    if pos.direction == Direction.LONG:
        return base_entry + unrealized * lock_ratio
    return base_entry - unrealized * lock_ratio


@dataclass(frozen=True)
class BookEntry:
    """One positionbook row: quantity, last price, and the broker's own realised P&L.

    `realised` is None when the broker did not report a figure - deliberately not 0.0, since
    zero is both a real P&L and the orphan-detection signal, and "absent" must not be able
    to impersonate either.
    """

    quantity: int
    ltp: float
    realised: "float | None" = None
    #: True when this open position's price has not changed for _STALE_PRICE_SECONDS, so it
    #: may be a refresh the sandbox refused rather than a market that stood still. Set by
    #: PositionTracker._mark_stale_prices(); never by the positionbook itself.
    stale: bool = False
    #: Where this row is booked. "" when the book did not say, which matches any position.
    exchange: str = ""
    product: str = ""
    #: The other rows the book holds for the same symbol (another product or exchange). The
    #: indexed entry is the last row for the symbol, as it always was; a tracked position takes
    #: its own row through _entry_for_position().
    siblings: "tuple[BookEntry, ...]" = ()


#: How long an open position's price may stay exactly unchanged before the tracker stops trusting
#: it. The sandbox keeps its last stored price when a valuation refresh is refused and the
#: positionbook carries no timestamp, so a frozen price is the only visible symptom. A liquid F&O
#: stock repeating one price for two minutes in session is not a market, it is a missed refresh.
#:
#: TEMPORARY SAFEGUARD, not true feed-freshness detection. It cannot tell a refused refresh from a
#: price that genuinely did not change, and it only notices after the full window. It exists
#: because OpenAlgo's positionbook exposes no price timestamp. Replace it when core exposes one
#: (or when a timestamped price source is added); do not tune it to chase other problems.
_STALE_PRICE_SECONDS = 120.0


def _index_positionbook(book) -> dict:
    """Index a positionbook response by symbol -> BookEntry.

    The per-symbol realised P&L is carried because the alternative - a portfolio-level
    delta - misattributes every close that shares a poll cycle with another. See
    _book_broker_close().
    """
    book_data: dict = {}
    earlier: dict = {}
    for entry in book:
        sym = entry.get("symbol", "")
        qty = int(entry.get("quantity", 0))
        ltp = float(entry.get("ltp", 0) or 0)
        raw = entry.get("today_realized_pnl", entry.get("pnl"))
        try:
            realised = None if raw is None else float(raw)
        except (TypeError, ValueError):
            realised = None
        if sym in book_data:
            earlier.setdefault(sym, []).append(book_data[sym])
        book_data[sym] = BookEntry(
            qty,
            ltp,
            realised,
            exchange=str(entry.get("exchange") or "").upper(),
            product=str(entry.get("product") or "").upper(),
        )
    for sym, rows in earlier.items():
        book_data[sym] = replace(book_data[sym], siblings=tuple(rows))
    return book_data


def _entry_for_position(book_data: dict, pos) -> "BookEntry | None":
    """The position book row that belongs to a tracked position, or None when it has none.

    The book can hold several rows for one symbol (a CNC row and a MIS row, or two exchanges).
    The row for a position is the one with the same exchange and product. A row that carries no
    exchange or product (a book that omits them) matches any position, and a position with no
    exchange matches any row. A position with NO product matches no row at all: unknown stays
    unknown. Among several matches an open row wins: a flat row
    must never hide a position the broker still holds.
    """
    top = book_data.get(pos.symbol)
    if top is None:
        return None
    exchange = (pos.exchange or "").upper()
    product = (pos.product or "").upper()
    if not product:
        return None  # unknown product: it must never be matched to some row that happens to exist
    matches = [
        row
        for row in (top, *getattr(top, "siblings", ()))
        if (not getattr(row, "exchange", "") or not exchange or row.exchange == exchange)
        and (not getattr(row, "product", "") or row.product == product)
    ]
    if not matches:
        return None
    return next((row for row in matches if row.quantity != 0), matches[0])


@dataclass
class TradeRecord:
    """Completed trade summary — one record per position lifecycle, appended to _completed_trades."""

    symbol: str
    direction: str  # "LONG" / "SHORT"
    strategy: str  # e.g. "ORB" — lets the EOD summary group/compare by strategy
    entry_price: float  # fill_price if available, else signal entry
    exit_price: float | None  # final exit price (None for time/force exits)
    original_qty: int
    total_pnl: float  # cumulative P&L across all exit legs (partial + final)
    r_multiple: float | None
    exit_types: list[str]  # e.g. ["TP1", "TP2"], ["SL"], ["TIME"], ["EXIT"]


@dataclass
class TrackedPosition:
    symbol: str
    strategy: str
    exchange: str
    product: str
    entry_price: float
    quantity: int
    sl: float
    tp: float
    direction: Direction = Direction.LONG
    entry_order_id: str = ""
    sl_order_id: str = ""
    exit_pending: bool = False  # True while an exit handler is actively processing this position
    time_exit_left_open: bool = False  # the time exit could not close it; the broker still holds it
    stop_filled_in_cancel: bool = False  # a stop filled while the exit sweep cancelled it
    claimed_exit: str = ""  # label of a full exit sent but unconfirmed (timed out); "" = none
    # The held exit's own order id, found by the poll (BUG-001). Read only where the closing EXIT
    # row's order_id is written. sl_order_id keeps naming the stop, which the close label, the
    # stop-status read and the cancel all depend on.
    exit_order_id: str = ""
    # True once the unconfirmed-exit sweep (main.sweep_unresolved_orders) has named a completed
    # held exit as this leg's closing order (BUG-041). Record only: read by _closing_label so
    # the close is not labelled as a filled stop. Set nowhere else; in-memory like the rest.
    sweep_booked_exit: bool = False
    fill_price: float = 0.0  # Actual broker fill price for the entry order (0 = unknown)
    original_quantity: int = 0  # Set by register() — qty at entry, unchanged through partial exits
    realized_pnl: float = (
        0.0  # P&L accumulated from partial exits (for W/L classification at full close)
    )
    exit_types: list[str] = field(default_factory=list)  # labels appended at each exit leg
    entry_time: datetime = field(default_factory=lambda: datetime.now(IST))
    be_stop_applied: bool = False  # True after no-progress detection moved SL to break-even
    ever_seen_nonzero_qty: bool = False  # True once positionbook confirmed qty > 0 (fill proof)
    # Entry-criteria context from the signal (Signal.context). Carried so the partial-exit path
    # can place the runner's stop at the level that triggered the entry.
    context: dict = field(default_factory=dict)
    # SigID from the originating alert (PineScript strategies only — Python-sourced strategies
    # leave this ""). Carried onto every exit this position ever writes via save_tracker_exit(),
    # so the ledger's sig_id-keyed reconciliation can pair a tracker-detected close (broker
    # SL-M fill beating the TradingView alert here, no-progress exit, time exit) back to its
    # entry. Without it, that close writes sig_id=NULL and the ledger reports both the real
    # entry (falsely OPEN_AT_EOD/NO_EXIT_EVENT) and the close (falsely NO_ENTRY) as broken —
    # 2026-09-17: every BREAKOUT position that closed via tracker detection did exactly this.
    sig_id: str = ""
    # Poll-loop SL re-retry bookkeeping (see PositionTracker._retry_missing_sl). Only
    # relevant while sl_order_id == "" — a position whose initial bracket placement
    # exhausted all bracket.max_sl_retries attempts.
    sl_retry_count: int = 0
    last_sl_retry_at: datetime | None = None
    # Flatness proof (see PositionTracker._absent_row_proven_flat): consecutive polls in which
    # the position book had no row for this position and nothing proved it closed.
    absent_polls: int = 0
    absent_alerted_at: float | None = None  # time.monotonic() of the last operator alert


#: Twin-stop audit of the order book: at most this often (one extra order-book read).
_STOP_AUDIT_INTERVAL_S = 120.0
#: A leg that shares its symbol with another is checked for a filled stop at most this often (E-08).
_SHARED_STOP_CHECK_S = 20.0
_DEAD_STOP_STATUSES = frozenset({"rejected", "cancelled", "canceled", "cancel"})

#: After the poll-loop SL re-attempts are exhausted, an unprotected position is reconciled and
#: tried again on this slow cycle for as long as it stays open and unprotected.
_UNPROTECTED_SLOW_CYCLE_S = 300.0


#: Remembers which date's day summary has already gone out. A file rather than in-memory
#: state because the watchdog restarts the engine every 5 minutes until 15:25, and the
#: scheduler's catch-up branch fires time_exit_all() on any start after 14:45 — against
#: counters that are empty because the process just began. Without this, a 14:50 restart
#: reports "No trades taken today." over the real summary sent minutes earlier.
_DAY_SUMMARY_MARKER = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "day_summary")


def _read_marker_for_today() -> "str | None":
    """The marker's raw content if it matches today, else None.

    Any read problem also reads as None: a corrupt or unreadable marker must never be able
    to suppress the summary indefinitely. Sending twice is a nuisance; going silent for the
    rest of the day is the failure that matters.
    """
    try:
        with open(_DAY_SUMMARY_MARKER, encoding="utf-8") as fh:
            content = fh.read().strip()
    except OSError:
        return None
    if content.split("|", 1)[0] != datetime.now(IST).date().isoformat():
        return None
    return content


def _summary_already_sent_today() -> bool:
    """True if today's summary is already recorded as sent."""
    return _read_marker_for_today() is not None


def _prior_summary_trade_count() -> "int | None":
    """The trade count today's already-sent summary reported, or None if unsent or unknown
    (a bare-date marker from before this field existed).

    2026-09-17: a summary that went out prematurely (mid-morning, some trades still to come)
    permanently suppressed the genuine EOD one for the rest of the day, because
    _summary_already_sent_today() only ever answered "sent or not" — with no way to tell
    "sent, but incompletely" apart from "sent, and correct". Comparing this against the
    current trade count in send_day_summary() lets a later, more-complete call correct an
    earlier short one instead of silently no-op'ing for the rest of the day.
    """
    content = _read_marker_for_today()
    if content is None or "|" not in content:
        return None
    try:
        return int(content.split("|", 1)[1])
    except ValueError:
        return None


def _mark_summary_sent(trade_count: int) -> None:
    try:
        os.makedirs(os.path.dirname(_DAY_SUMMARY_MARKER), exist_ok=True)
        with open(_DAY_SUMMARY_MARKER, "w", encoding="utf-8") as fh:
            fh.write(f"{datetime.now(IST).date().isoformat()}|{trade_count}")
    except OSError as e:
        logger.warning(f"Could not record day-summary marker: {e}")


#: Order statuses that mean the order can still execute (as executor._find_resting_sl_order).
# How long the time exit waits for a signal exit already running on a leg (E-06).
_EXIT_LOCK_WAIT_SECONDS = 45.0

#: Time budget for the cancel and order-book stages of one time-exit pass. The pass starts at the
#: time-exit minute (14:45, polled every 5 s) and the independent 14:55 square-off task is the
#: failsafe, so 300 s leaves about 295 s after the budget for one read and wait still in flight,
#: the verify stage and the booking. A dead order book costs about 19 s per read (api.timeout 5 s
#: x 3 tries). When the budget is gone a strategy is neither read nor cancelled again and is not
#: closed: it stays tracked and an alert goes out (see _square_off_strategies).
_TIME_EXIT_BUDGET_S = 300.0

_BUDGET_DETAIL = "the time exit's time budget ran out before the order book could be confirmed"
_BUDGET_CLOSE_DETAIL = "the time exit's time budget ran out before the close could be sent"

#: The clock the budget reads; tests replace it.
_monotonic = time.monotonic


def _now_ist() -> datetime:
    """Wall-clock now in IST (the market-time zone used across this module); tests replace it."""
    return datetime.now(IST)


#: IST time of day from which the missing-stop retry may act again on a leg the time exit left
#: open: the 14:55 square-off has had its five minutes.
_FAILSAFE_WINDOW_END_IST = (15, 0)


def _before_failsafe_window_end() -> bool:
    now = _now_ist()
    return (now.hour, now.minute) < _FAILSAFE_WINDOW_END_IST


#: Wall-clock end of a time-exit pass, IST. Nothing in the pass (read, cancel, wait, close)
#: begins after it. The independent 14:55:00 square-off task is the failsafe and keeps the 30 s
#: between the two; a call gated by its worst-case cost below ends before this instant, so the
#: margin stays 30 s, and even one ungated 19 s order-book read in flight leaves 11 s.
_TIME_EXIT_HARD_DEADLINE_IST = (14, 54, 30)

# Worst-case costs the pass gates on. They follow the settings (api.timeout, api.order_timeout).
# The try counts and waits inside api_client (3 tries for the order book, 2 s between them; 3
# reads for a fill price, 1 s between them) are fixed in that module's code and mirrored here;
# if they change, change them here too (with api.timeout 5 s and order_timeout 20 s: 19, 5, 10,
# 17 and 25 s).
_API_CALL_WORST_S = _cfg.api_timeout  # one net-position read, one cancel, one status check
_ORDERBOOK_READ_WORST_S = 3 * _cfg.api_timeout + 2 * 2.0  # 3 tries, two 2 s waits
_CANCEL_CALL_WORST_S = 2 * _cfg.api_timeout  # cancel_order + the status check after a failed one
_FILL_READ_WORST_S = 3 * _cfg.api_timeout + 2 * 1.0  # fetch_order_fill_price: 3 reads, two 1 s waits
_CLOSE_BEGIN_MIN_S = _cfg.api_timeout + _cfg.order_timeout  # net-position read + one exit order
#: Placing the protective stop inside the pass: one order (order_timeout) and the order-book read
#: that confirms it. place_sl_order itself may retry; the call is cut off at the time left.
_STOP_PLACE_MIN_S = _cfg.order_timeout + _ORDERBOOK_READ_WORST_S
#: Kept free for the final state read of a strategy this pass cancelled for: one order-book read
#: and one net-position read. Confirmation and close work stops this early, so that read can run.
_PROTECT_RESERVE_S = _ORDERBOOK_READ_WORST_S + _API_CALL_WORST_S
#: Time a strategy needs before its FIRST cancel: two cancels (a stop and a target, 2 x 10 s), the
#: confirmation read 19 s, one wait 2 s, the net-position read 5 s, the exit order 20 s and the
#: final state read. Without it the cancel is not sent and the stop stays as it is.
_CANCEL_START_MIN_S = 2 * _CANCEL_CALL_WORST_S + _ORDERBOOK_READ_WORST_S + 2 + _CLOSE_BEGIN_MIN_S + _PROTECT_RESERVE_S
_WORKING_ORDER_STATUSES = ("trigger pending", "open", "pending")
_BASELINE_READ_ATTEMPTS = 3  # startup reads of the day's realised P&L before giving up
_BASELINE_RETRY_SECONDS = 2.0


#: A failing poll is logged on its first failure and then at most this often while it keeps failing.
_POLL_ALERT_INTERVAL_S = 300


def flag_entry_exposure(symbol, exchange) -> tuple:
    """Keep the (symbol, exchange) of an entry whose fill is positive or unknown in the unresolved
    registry (BUG-084): no later hold release or position rebuild may drop it. Returns the key."""
    key = unresolved_identity_key(symbol, exchange)
    UNRESOLVED_BROKER_IDENTITIES.add(key)
    UNRESOLVED_MANUAL_KEYS.add(key)
    return key


def describe_entry_fill(filled) -> str:
    """Log wording for an entry order's filled quantity: None is UNKNOWN, never zero."""
    return "UNREADABLE (unknown, treated as possible exposure)" if filled is None else f"{filled} (real exposure)"


def describe_kept_stop(sl_order_id) -> str:
    """Log wording naming the working stop of an entry that is kept with an unproven fill."""
    if sl_order_id:
        return (
            f"last known stop order {sl_order_id}: if the entry did not fill, "
            "cancel the last known stop by hand or it can open a reverse position"
        )
    return (
        "no stop order id is known: check the broker for a working stop, because if the entry "
        "did not fill it can open a reverse position"
    )


def _eod_verdict(day: dict, failed: bool = False) -> tuple[str, str]:
    """(operational, exit) for the EOD day totals. Pure: no I/O.

    operational is FAIL when the pass raised, else PASS. exit is UNRESOLVED when any leg is
    partial, still open or unverifiable, when an unresolved identity is not an intentional
    late-entry hold, or when eligible legs are not all closed. Held legs are not a failure: they
    are counted apart (`held`). With no eligible leg and nothing unresolved the exit path was not
    exercised (NOT_TESTED), unless the pass raised (then it is unknown, so UNRESOLVED).
    """
    eligible = int(day.get("eligible", 0))
    unresolved = int(day.get("unresolved_exposure", 0))
    held = min(int(day.get("held", 0)), unresolved)
    bad = int(day.get("partial", 0)) + int(day.get("still_open", 0)) + int(day.get("unverifiable", 0))
    other_unresolved = unresolved - held
    operational = "FAIL" if failed else "PASS"
    if bad or other_unresolved or (eligible and int(day.get("closed", 0)) < eligible):
        return operational, "UNRESOLVED"
    if eligible == 0:
        return operational, "UNRESOLVED" if failed else "NOT_TESTED"
    return operational, "PASS"


class PositionTracker:
    """Monitors open positions by polling OpenAlgo API.

    When a position closes (quantity drops to 0), it computes approximate P&L
    and updates the risk engine's loss counters.
    """

    def __init__(self, risk_engine: RiskEngine, poll_interval: int = 30):
        self._positions: dict[str, TrackedPosition] = {}
        #: Alert-only orphan detector (orphan_watch): built on first use, runs as a background task.
        self._orphan_detector = None
        self._orphan_task: asyncio.Task | None = None
        self._orphan_last_started: float | None = None  # time.monotonic()
        self._risk_engine = risk_engine
        self._poll_interval = poll_interval
        self._running = False
        self._last_poll_ok_at: datetime | None = None  # IST; see last_poll_ok_at
        self._poll_failures = 0  # consecutive failed polls
        self._poll_alerted = False  # a failure alert went out and no recovery notice has yet
        self._poll_last_alert_at: float | None = None  # time.monotonic() of the last failure alert
        self._last_realised_pnl: float = 0.0
        self._pnl_lock: asyncio.Lock = asyncio.Lock()  # serialise _last_realised_pnl updates
        self._time_exit_active: bool = False  # True while time_exit_all() is in progress
        #: _monotonic() value after which the running time-exit pass stops reading and cancelling.
        self._time_exit_deadline: float | None = None
        #: _monotonic() value of the wall-clock hard deadline (14:54:30 IST) of the running pass.
        self._time_exit_hard_deadline: float | None = None
        # This pass: strategy -> {order id: row} of every order a cancel was sent for; strategies
        # whose close could not begin in time; strategies already alerted (one alert each).
        self._cancel_sent: dict[str, dict[str, dict]] = {}
        # The same, only the cancels the broker ACCEPTED (cancel_order returned True). A cancel
        # that lost the race to a fill is in _cancel_sent (it keeps the time reserve) but not here.
        self._cancel_accepted: dict[str, dict[str, dict]] = {}
        self._deadline_unclosed: set[str] = set()
        self._skip_alerted: set[str] = set()
        # tracked key -> id of the MARKET order the square-off sent to close that leg
        self._square_off_orders: dict[str, str] = {}
        # When the last time-exit pass began: the lower bound for finding its late fills (BUG-034).
        self._time_exit_started: datetime | None = None
        # EOD pass state (per group, reset by time_exit_all): legs whose exit was attempted and
        # legs left without an exit, with the outcome and the evidence; plus the day totals.
        self._eod_time: str = ""
        self._eod_attempt_keys: set = set()
        self._eod_nothing_to_exit: set = set()
        self._eod_in_pass: bool = False
        self._eod_catch_up: bool = False  # set by the scheduler for a pass run after a (re)start
        self._eod_prior: dict = {}  # leg key -> (outcome, evidence): no exit sent, see the catch-up scan
        self._eod_blocked: dict = {}
        self._eod_outcomes: dict = {}
        self._eod_day: dict = {}
        self._eod_held: int = 0  # legs the last _eod_split left alone for an intentional late-entry hold
        self._eod_failed: str = ""  # exception class of a failed pass earlier today; kept until the final summary
        self._last_stop_audit: float | None = None  # time.monotonic() of the last twin-stop audit
        self._shared_stop_checked: dict[str, float] = {}
        # Day summary counters (reset at midnight via TimeExitScheduler)
        self._day_trades: int = 0
        self._day_wins: int = 0
        self._day_losses: int = 0
        self._day_time_exits: int = 0  # positions force-closed at 15:00 (not W or L)
        self._day_pnl: float = 0.0
        self._day_no_progress_exits: int = 0  # firings of no-progress gate today (chop signal)
        self._chop_tightener_logged: bool = False  # one-shot info log when tightener engages
        # Date whose summary has been sent in THIS process. Paired with the on-disk
        # marker above, which covers restarts.
        self._day_summary_date = None
        self._completed_trades: list[TradeRecord] = []  # one record per closed position
        # Per-(key, log-kind) throttle to suppress repeated debug lines on every 5s poll.
        # Value = last time we emitted that log line for the position/kind pair.
        self._last_debug_log: dict[tuple[str, str], datetime] = {}
        #: Strategies whose unrealised loss was reported on the last poll — so one whose
        #: positions have all closed gets an explicit 0.0 rather than keeping a stale figure
        #: that would go on throttling it. See _push_unrealised().
        self._reported_unrealised: set = set()
        #: (symbol, exchange, product) -> (price, time.monotonic() when that price last changed).
        #: See _mark_stale_prices().
        self._price_seen: dict[tuple, tuple[float, float]] = {}
        # monotonic time of the last stand-down CRITICAL log (E-04), None before the first
        self._standdown_logged_at: float | None = None
        #: (symbol, exchange, product) rows already reported stale, so a freeze is logged once,
        #: not every 5s poll.
        self._stale_reported: set[tuple] = set()
        #: position key -> that leg's last unrealised loss computed from a fresh price. A leg
        #: on a stale price keeps this figure. See _push_unrealised().
        self._leg_loss: dict[str, float] = {}
        #: Consecutive failed positionbook polls, and whether the outage has been reported.
        #: See _POSITIONBOOK_OUTAGE_POLLS.
        self._positionbook_failures = 0
        self._positionbook_outage_alerted = False


    def _should_log_debug(self, key: str, kind: str, interval_sec: int = 60) -> bool:
        """Return True if enough time has elapsed since the last debug log for this key/kind."""
        now = datetime.now(IST)
        last = self._last_debug_log.get((key, kind))
        if last is None or (now - last).total_seconds() >= interval_sec:
            self._last_debug_log[(key, kind)] = now
            return True
        return False

    @property
    def tracked_count(self) -> int:
        return len(self._positions)

    @staticmethod
    def _key(symbol: str, strategy: str) -> str:
        """Normalise lookup key — upper-case both components to absorb case drift in signals."""
        return f"{symbol.upper()}:{strategy.upper()}"

    def tracked_positions(self) -> list[TrackedPosition]:
        """A snapshot of every tracked position."""
        return list(self._positions.values())

    def register(self, position: TrackedPosition) -> None:
        """Register a new position to track. Sets original_quantity from quantity if not provided."""
        if position.original_quantity == 0:
            position.original_quantity = position.quantity
        key = self._key(position.symbol, position.strategy)
        self._positions[key] = position
        logger.info(f"Tracking position: {key} qty={position.quantity}")

    def other_strategies_signed_qty(
        self, symbol: str, exchange: str, product: str, exclude_strategy: str
    ) -> int:
        """Signed quantity (long +, short -) other strategies hold on the same broker position.

        The broker nets by (symbol, exchange, product) with no strategy dimension, so a net
        figure includes every strategy that touched the symbol. This is the part of it that
        is not `exclude_strategy`'s, per this tracker's books.
        """
        total = 0
        for p in self._positions.values():
            if p.strategy == exclude_strategy:
                continue
            if (p.symbol, p.exchange, p.product) != (symbol, exchange, product):
                continue
            total += p.quantity if p.direction == Direction.LONG else -p.quantity
        return total

    def other_strategy_exit_in_flight(
        self, symbol: str, exchange: str, product: str, exclude_strategy: str
    ) -> bool:
        """True while another strategy is mid-exit on the same broker position.

        The broker nets by symbol, and an exit order can fill before the tracker unregisters the
        position. In that window net minus other-strategy quantity is wrong for everyone else
        (2026-10-13 HINDALCO: net 0, tracker still held +320, so the other tag's share read as
        -320 and a BUY 320 went out). Callers deriving a position from the net must wait.
        """
        return any(
            p.strategy != exclude_strategy
            and (p.symbol, p.exchange, p.product) == (symbol, exchange, product)
            and p.exit_pending
            for p in self._positions.values()
        )

    async def fetch_own_position(
        self, symbol: str, strategy: str, exchange: str, product: str
    ) -> "int | None":
        """Signed broker quantity attributable to `strategy`, or None if the broker is unreachable.

        Net broker quantity minus what other tracked strategies hold on the same symbol, so
        BREAKOUT and BREAKOUT-PY never mistake each other's shares for their own.
        """
        net = await fetch_net_position(symbol, strategy, exchange, product)
        if net is None:
            return None
        return net - self.other_strategies_signed_qty(symbol, exchange, product, strategy)

    async def fetch_own_position_proven(
        self, symbol: str, strategy: str, exchange: str, product: str
    ) -> "int | None":
        """Like fetch_own_position, but only from a position-book ROW; None means UNKNOWN.

        OpenAlgo's openposition answers 0 for a missing row and for a failed read (Flattrade
        turns a failed PositionBook reply into an empty list), so a 0 from it proves nothing.
        Here an unreadable book, or a book with no row for this symbol / exchange / product,
        returns None and never 0. A row's quantity (0 included) is the broker's own answer.
        """
        book = await fetch_positionbook()
        if book is None:
            return None
        probe = SimpleNamespace(symbol=symbol, exchange=exchange, product=product)
        row = _entry_for_position(_index_positionbook(book), probe)
        if row is None:
            return None
        return row.quantity - self.other_strategies_signed_qty(symbol, exchange, product, strategy)

    def find_position(self, symbol: str, strategy: str) -> "TrackedPosition | None":
        """Look up a tracked position by symbol and strategy. Returns None if not found."""
        return self._positions.get(self._key(symbol, strategy))

    def unregister(self, symbol: str, strategy: str) -> "TrackedPosition | None":
        """Remove and return a tracked position. Returns None if not found."""
        key = self._key(symbol, strategy)
        pos = self._positions.pop(key, None)
        if pos:
            logger.info(f"Unregistered position: {key}")
            # BUG-042: a stop of this position still being placed (sandbox) is no longer waited
            # for; if it lands on the closed position, resolve_stray_stops cancels it.
            try:
                retire_episode(
                    _stop_key(pos), getattr(pos, "entry_order_id", "") or "", "position closed"
                )
            except Exception:  # noqa: BLE001 - bookkeeping must not break unregister
                logger.exception(f"Could not retire the stop episode of {key}")
        # Purge stale throttle entries for this key so a later re-entry starts fresh
        for kind in ("age", "poll_wait"):
            self._last_debug_log.pop((key, kind), None)
        # ... and the position's exit lock, for the same reason (see main._release_exit_lock).
        # Imported here rather than at module scope: main imports tracker, not the reverse.
        try:
            from signal_engine.engine.main import _release_exit_lock

            _release_exit_lock(symbol, strategy)
        except Exception as e:  # noqa: BLE001 - bookkeeping must not break unregister
            logger.debug(f"Could not release exit lock for {key}: {e}")
        return pos

    def record_exit(
        self,
        pnl: float,
        is_partial: bool = False,
        total_pnl: float | None = None,
        new_realised_pnl: float | None = None,
        exit_types: list | None = None,
    ) -> None:
        """Record an exit event in day summary counters.

        Partial exits only accumulate P&L — they do NOT count as completed trades.
        A trade is counted once, at the final (full) exit.

        Args:
            pnl: Realised P&L delta for this specific exit leg.
            is_partial: True for partial exits (TP1 with runner remaining). Does not
                count as a completed trade — only updates _day_pnl.
            total_pnl: Cumulative P&L for the full trade (all legs). Used for W/L
                classification on full exit. If omitted, pnl is used instead.
            new_realised_pnl: Updated cumulative realised P&L from broker API snapshot.
            exit_types: The close's exit types. A close the clock or the execution guard made
                (db.NOT_DECIDED_EXIT_TYPES) is a trade but neither a win nor a loss, as in the
                database-backed summary; TIME and SQUAREOFF count as time exits.
        """
        self._day_pnl += pnl
        if not is_partial:
            effective_pnl = total_pnl if total_pnl is not None else pnl
            self._day_trades += 1
            kinds = set(exit_types or [])
            if kinds & db.NOT_DECIDED_EXIT_TYPES:
                if kinds & db.TIME_EXIT_TYPES:
                    self._day_time_exits += 1
            elif effective_pnl >= 0:
                self._day_wins += 1
            else:
                self._day_losses += 1
        if new_realised_pnl is not None:
            self._last_realised_pnl = new_realised_pnl
        logger.info(
            f"Exit recorded (partial={is_partial}): pnl={pnl:,.2f} total={total_pnl} "
            f"day_trades={self._day_trades} wins={self._day_wins} losses={self._day_losses} "
            f"day_pnl={self._day_pnl:,.2f}"
        )

    def add_trade_record(self, record: TradeRecord) -> None:
        """Append a completed trade record for EOD summary."""
        self._completed_trades.append(record)

    async def book_close(
        self,
        pos,
        *,
        pnl_delta: float,
        exit_price: "float | None",
        exit_types: list,
        hold_minutes: int,
        max_trades: "int | None" = None,
        new_realised_pnl: "float | None" = None,
    ) -> TradeRecord:
        """Book a position that has closed for good, and return its trade record.

        Single home for what every full-close path shares: derive the trade's
        economics, file the trade record, advance the day counters, and log the
        close. Used by the signal-driven exit, the SL-HIT reconcile and
        the tracker's own close detection.

        The caller keeps what is specific to its path — cancelling broker orders,
        unregistering the position, releasing the risk slot, and deciding whether the
        day summary should now go out.

        Time exit does not use this: it books its own close and attributes P&L
        across positions rather than per close.

        The EXIT row's order id is pos.exit_order_id when set (the held exit the poll adopted,
        BUG-001), else pos.sl_order_id. pos.sl_order_id still drives the stop-status read, the
        cancel and the close label in _record_closed_trade; the exit's id never does.
        """
        base_price = pos.fill_price if pos.fill_price > 0 else pos.entry_price
        total_pnl = pos.realized_pnl + pnl_delta
        record = TradeRecord(
            symbol=pos.symbol,
            direction=pos.direction.value,
            strategy=pos.strategy,
            entry_price=base_price,
            exit_price=exit_price,
            original_qty=pos.original_quantity or pos.quantity,
            total_pnl=total_pnl,
            r_multiple=_compute_r(
                total_pnl, pos.original_quantity or pos.quantity, base_price, pos.sl
            ),
            exit_types=exit_types,
        )
        self.add_trade_record(record)
        # The audit trail, not just the in-memory record. Without this the close reaches the
        # day counters but never trades.db - which every performance report and
        # the ledger read - so the next restart's reconciliation books it a second time from
        # the broker's figures. See db.save_tracker_exit().
        #
        # quantity is the REMAINING size at close (pos.quantity, decremented by main.py on
        # every partial exit) - not original_quantity. order_id is the order that actually
        # closed this leg (pos.sl_order_id: the live stop, or the no-progress market exit,
        # which also stores its id there - see _no_progress_market_exit), left blank (falls
        # back to "-TRACKER-") when truly unknown. Reusing entry_order_id/original_quantity
        # here corrupted the audit trail for every multi-leg position: the ledger's
        # order_id-keyed reconciliation could never find the real closing broker fill, and
        # always saw a phantom "trades the engine never sent" of the true size (2026-09-21).
        self._save_close_row(
            pos,
            exit_price=exit_price,
            total_pnl=total_pnl,
            exit_types=exit_types,
            order_id=pos.exit_order_id or pos.sl_order_id,
        )
        self.record_exit(
            pnl=pnl_delta,
            is_partial=False,
            total_pnl=total_pnl,
            new_realised_pnl=new_realised_pnl,
            exit_types=exit_types,
        )
        return record

    @staticmethod
    def _save_close_row(
        pos, *, exit_price, total_pnl: float, exit_types: list, order_id: str,
        extra_context: "dict | None" = None,
    ) -> None:
        """The one place a position's closing EXIT row is written (book_close, time exit).

        includes_leg_pnl records how much of total_pnl the position had already realised from
        partial legs when it closed, so db.fetch_day_trades() can tell a cumulative close from
        one that does not contain its legs. quantity is the REMAINING size at close.
        """
        db.save_tracker_exit(
            strategy=pos.strategy,
            symbol=pos.symbol,
            entry=pos.entry_price,
            sl=pos.sl,
            tp=pos.tp,
            quantity=pos.quantity,
            exit_price=exit_price,
            pnl=total_pnl,
            exit_types=exit_types,
            order_id=order_id,
            sig_id=pos.sig_id,
            includes_leg_pnl=pos.realized_pnl,
            extra_context=extra_context,
        )

    async def send_day_summary(self) -> None:
        """Mark the trading day done and run the reconciliation canary. No-op if already done
        today with nothing new to report since.

        Called when the last open position closes (SL hit or TP exit), and again at
        time_exit if any positions remain. Deduped via _day_summary_sent flag.

        Unconditional — does not check whether positions remain or what time it is.
        Callers that fire this the moment a position book empties should go through
        maybe_send_day_summary() instead; this is the low-level primitive time_exit_all()
        itself uses once the day is genuinely over.

        Self-correcting: if the day was already marked today but trades.db now shows MORE
        completed trades than that mark recorded, this marks it again (and re-runs the canary) rather than
        staying silent for the rest of the day. 2026-09-17: a premature send (a handful of
        trades in, mid-morning) permanently blocked the real 14:45 EOD summary under the old
        pure "sent or not" guard — every caller of this method already applies its own gate
        on WHEN it's appropriate to call (maybe_send_day_summary's 30-minute-of-time-exit
        window, or time_exit_all() itself), so by the time execution reaches here a repeat
        call is exactly the case this correction exists for.
        """
        today = datetime.now(IST).date()
        _records, counts = self._day_from_db()
        if self._day_summary_date == today or _summary_already_sent_today():
            prior_count = _prior_summary_trade_count()
            if prior_count is None or counts["trades"] <= prior_count:
                return
            logger.warning(
                f"Day summary: the earlier mark today covered only {prior_count} trade(s); "
                f"{counts['trades']} are on record now - marking the day again."
            )
        # No message is sent (outgoing Telegram notifications were removed in November 2026;
        # the day is on the P&L and Performance pages). The day is marked done and the
        # reconciliation canary below still runs, in the same cases as before the removal.
        logger.info(f"Day summary: {counts['trades']} trade(s) on record; day marked done")
        self._day_summary_date = today
        _mark_summary_sent(counts["trades"])

        # The canary, right after the day is reported: does trades.db agree with the broker?
        # Nothing compared the two before, which is how 2026-09-11 reported +986.41 on a real
        # +119.31 with full confidence. See signal_engine/engine/reconcile.py.
        try:
            from signal_engine.engine import reconcile

            await reconcile.check_and_alert()
        except Exception as e:  # noqa: BLE001 - the canary must never break the summary
            logger.warning(f"Day summary: reconciliation check failed: {e}")

    def _day_from_db(self):
        """(trade_records, counts) for today, read from trades.db.

        The in-memory counters are only what happened since the engine last started, so a
        mid-day restart used to silently truncate the day - twice on 2026-09-11. The database
        is complete now that tracker-detected closes write EXIT rows (db.save_tracker_exit),
        so it is the source. Memory remains the fallback: a reporting failure should leave
        the summary stale, never empty.
        """
        try:
            rows = db.fetch_day_trades(self._trade_mode_for_db())
        except Exception as e:  # noqa: BLE001
            logger.warning(
                f"Day summary: could not read trades.db ({e}) - falling back to this "
                "session's in-memory counters, which exclude anything before the last restart"
            )
            memory = (
                self._completed_trades,
                {
                    "trades": self._day_trades,
                    "wins": self._day_wins,
                    "losses": self._day_losses,
                    "net_pnl": self._day_pnl,
                    "time_exits": self._day_time_exits,
                    "execution_exits": 0,
                },
            )
            return memory

        records = [
            TradeRecord(
                symbol=r["symbol"],
                direction="LONG",
                strategy=r["strategy"],
                entry_price=r["entry"],
                exit_price=r["exit_price"],
                original_qty=r["quantity"],
                total_pnl=r["total_pnl"],
                r_multiple=_compute_r(r["total_pnl"], r["quantity"], r["entry"], r["sl"]),
                exit_types=r["exit_types"],
            )
            for r in rows
        ]
        records = _dedupe_breakingtrade_overlap(records)
        # Same classification the day counters use: a TIME exit is a trade but not a decided
        # win or loss - the clock closed it, not the strategy's own rule.
        # The same holds for a BAD_FILL_CLOSE: the execution guard closed it, which says
        # nothing about the entry rule. Both still count in trades and in net P&L, because
        # the money is real; only the win rate, a statement about the strategy, leaves them out.
        decided = [r for r in records if not (set(r.exit_types or []) & db.NOT_DECIDED_EXIT_TYPES)]
        counts = {
            "trades": len(records),
            "wins": sum(1 for r in decided if r.total_pnl >= 0),
            "losses": sum(1 for r in decided if r.total_pnl < 0),
            "net_pnl": sum(r.total_pnl for r in records),
            "time_exits": sum(1 for r in records if set(r.exit_types or []) & db.TIME_EXIT_TYPES),
            "execution_exits": sum(
                1 for r in records if db.EXIT_BAD_FILL_CLOSE in (r.exit_types or [])
            ),
        }
        return records, counts

    def _maybe_start_orphan_check(self) -> None:
        """Start one background orphan-detector pass when due. Never blocks the poll, never raises.

        ALERT ONLY (orphan_watch): reads the order book and position book, logs CRITICAL, sends
        nothing. At most one pass runs at a time, at most every orphan_watch.check_interval_seconds.
        """
        try:
            from signal_engine.engine import orphan_config, orphan_watch
            from signal_engine.engine.executor import (
                UNRESOLVED_BROKER_IDENTITIES,
                UNRESOLVED_MANUAL_KEYS,
                UNRESOLVED_STARTUP_KEYS,
            )

            cfg = orphan_config.get()
            mode = self._trade_mode_for_db()
            if not (cfg.enabled_live if mode == "live" else cfg.enabled_analyze if mode == "analyze" else False):
                return
            if self._time_exit_active:
                return
            if self._orphan_task is not None and not self._orphan_task.done():
                return
            now_m = time.monotonic()
            if self._orphan_last_started is not None and now_m - self._orphan_last_started < cfg.check_interval_seconds:
                return
            self._orphan_last_started = now_m
            if self._orphan_detector is None:
                self._orphan_detector = orphan_watch.OrphanDetector(cfg, _cfg.exchange)
            src = orphan_watch.Sources(
                fetch_orderbook=fetch_orderbook,
                fetch_positionbook=fetch_positionbook,
                tracked=self.tracked_positions,
                holds=order_reconcile.entry_holds,
                acknowledged=lambda: (
                    {(s, e) for s, e in UNRESOLVED_BROKER_IDENTITIES}
                    | {(s, e) for s, e in UNRESOLVED_STARTUP_KEYS}
                    | {(s, e) for s, e in UNRESOLVED_MANUAL_KEYS}
                ),
                now=lambda: datetime.now(IST),
            )
            self._orphan_task = asyncio.create_task(
                orphan_watch.run_pass(self._orphan_detector, src), name="orphan-watch"
            )
            self._orphan_task.add_done_callback(self._orphan_task_done)
        except Exception:  # noqa: BLE001 - an alert-only check must never break the poll
            logger.exception("Orphan check could not start")

    @staticmethod
    def _orphan_task_done(task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.opt(exception=task.exception()).error("Orphan check pass failed")

    @staticmethod
    def _trade_mode_for_db() -> str:
        """The mode trades.db is stamping rows with right now - set once by startup."""
        return db._TRADE_MODE

    async def maybe_send_day_summary(self) -> None:
        """Send the day summary now, unless positions remain open or the day could
        plausibly still have trading left in it.

        "No open positions right now" is not the same as "done trading for the day":
        a genuine SL/TP exit can empty the book mid-morning while the entry window and
        max_trades_per_day still have room. send_day_summary() is one-shot (guarded by
        _day_summary_sent), so calling it the instant positions hit zero would
        permanently lock in an incomplete tally for the rest of the session — every
        later trade would still update the in-memory counters but never reach the
        day-done marker. Deferred to within 30 minutes of the scheduled time exit, or sent
        immediately if time_exit is disabled entirely (nothing to defer to).

        Every full-close path should call this rather than send_day_summary()
        directly: the signal-driven paths in main.py (SL-HIT reconcile, full TP exit,
        the invalid-partial-remainder conversion) and the tracker's own broker-close
        polling (_maybe_send_day_summary) all share this one gate.
        """
        if self._positions:
            return
        from signal_engine.common.config import settings as _settings

        if not _settings.time_exit_enabled:
            await self.send_day_summary()
            return
        now = datetime.now(IST)
        time_exit_today = now.replace(
            hour=_settings.time_exit_hour,
            minute=_settings.time_exit_minute,
            second=0,
            microsecond=0,
        )
        if (time_exit_today - now).total_seconds() / 60 <= 30:
            await self.send_day_summary()

    #: Consecutive failed positionbook polls before the outage is escalated. One failure is
    #: noise - the next cycle is tracking.poll_interval away. Six at 5s is ~30 seconds of the
    #: tracker being BLIND: no close detection, no no-progress gate, no time-exit trigger.
    #: On 2026-09-11 a 403 burst produced 16 in a row (11:50-11:52 IST) and the only trace
    #: was one WARNING per cycle, found afterwards in OpenAlgo's traffic log rather than the
    #: engine's own.
    _POSITIONBOOK_OUTAGE_POLLS = 6

    async def _note_positionbook_failure(self) -> None:
        """Count a failed poll and escalate once the tracker has been blind long enough."""
        self._positionbook_failures += 1
        logger.warning(
            f"check_positions: positionbook fetch failed "
            f"({self._positionbook_failures} in a row) - skipping this poll cycle"
        )
        if (
            self._positionbook_failures < self._POSITIONBOOK_OUTAGE_POLLS
            or self._positionbook_outage_alerted
        ):
            return
        message = (
            f"POSITION TRACKING BLIND\n{self._positionbook_failures} consecutive positionbook "
            f"failures. Close detection, no-progress gates and the time exit are all stalled "
            f"for {len(self._positions)} open position(s) until OpenAlgo answers again."
        )
        logger.critical(message.replace("\n", " "))
        self._positionbook_outage_alerted = True

    async def _note_positionbook_success(self) -> None:
        """Clear the outage counter, announcing recovery if one was reported."""
        if self._positionbook_outage_alerted:
            self._positionbook_outage_alerted = False
            failures = self._positionbook_failures
            logger.info(f"Positionbook recovered after {failures} failed polls")
        self._positionbook_failures = 0

    def _push_unrealised(self, book_data: dict) -> None:
        """Report each strategy's mark-to-market unrealised LOSS to the risk engine.

        check_exposure() has always added this to the day's realised loss before testing the
        daily limit — but nothing ever called update_unrealised(), so the term was
        permanently 0.0 and the "combined" gate was only ever the realised half. The poll
        loop is the natural place: it already has every open position and a fresh LTP for
        each from the same positionbook call.

        Only losses count. A position in profit reports 0.0 rather than a negative loss —
        the daily limit ADDS this figure to realised losses, so letting a winner credit
        against it would let one open runner mask a day of stop-outs. Every strategy with a
        tracked position is reported each cycle, and a strategy whose positions have all
        closed is explicitly zeroed, so a stale figure can never keep throttling it.
        """
        losses: dict[str, float] = dict.fromkeys(self._reported_unrealised, 0.0)
        leg_loss: dict[str, float] = {}
        for key, pos in self._positions.items():
            losses.setdefault(pos.strategy, 0.0)
            book_entry = _entry_for_position(book_data, pos)
            if book_entry is not None and book_entry.stale:
                # A frozen price may be a refresh the sandbox refused. Keep what the last fresh
                # price said about this leg: it is never better than what was last confirmed.
                held = self._leg_loss.get(key, 0.0)
                leg_loss[key] = held
                losses[pos.strategy] += held
                continue
            ltp = book_entry.ltp if book_entry else 0.0
            base = pos.fill_price or pos.entry_price
            if not ltp or not base:
                continue  # no usable mark - skip this leg rather than invent one
            move = (ltp - base) if pos.direction == Direction.LONG else (base - ltp)
            loss = abs(move) * abs(pos.quantity) if move < 0 else 0.0
            leg_loss[key] = loss
            losses[pos.strategy] += loss
        self._leg_loss = leg_loss

        # update_unrealised replaces the stored figure. In live mode every strategy shares one
        # bucket, so reporting them one by one left only the last strategy's loss (R-02): sum the
        # losses per bucket first.
        by_bucket: dict[str, tuple[str, float]] = {}
        for strategy, loss in losses.items():
            bucket = self._risk_engine.bucket_for(strategy)
            first, total = by_bucket.get(bucket, (strategy, 0.0))
            by_bucket[bucket] = (first, total + loss)
        for strategy, loss in by_bucket.values():
            self._risk_engine.update_unrealised(loss, strategy)
        self._reported_unrealised = {
            s for s in losses if s in {p.strategy for p in self._positions.values()}
        }

    def _mark_stale_prices(self, book_data: dict, now: float | None = None) -> dict:
        """Return book_data with `stale` set on each open position whose price has frozen.

        Only an open position (quantity != 0) with a usable price (> 0) is judged: a closed
        row's price is a fixed execution price by design, and a zero price is already unusable.
        A symbol seen for the first time, or after leaving the book, starts fresh, so a freeze
        that began before a restart is only caught after a further _STALE_PRICE_SECONDS.
        """
        now = time.monotonic() if now is None else now
        out: dict = {}
        seen: dict[tuple, tuple[float, float]] = {}

        present: set[tuple] = set()
        stale_now: set[tuple] = set()
        multi = {sym for sym, entry in book_data.items() if entry.siblings}

        def label(key: tuple) -> str:
            # A single-row symbol logs by its name alone; a multi-row one names the row.
            return key[0] if key[0] not in multi else "|".join(key)

        def judge(sym: str, entry: BookEntry) -> BookEntry:
            # Every row, the indexed top one included, is keyed by (symbol, exchange, product), so
            # a change of row order between polls cannot swap two rows' price histories.
            key = (sym, entry.exchange, entry.product)
            present.add(key)
            if entry.quantity == 0 or entry.ltp <= 0:
                return entry
            prev = self._price_seen.get(key)
            changed_at = prev[1] if prev is not None and prev[0] == entry.ltp else now
            seen[key] = (entry.ltp, changed_at)
            stale = (now - changed_at) > _STALE_PRICE_SECONDS
            if stale and key not in self._stale_reported:
                self._stale_reported.add(key)
                logger.warning(
                    f"{label(key)}: price {entry.ltp:.2f} unchanged for {now - changed_at:.0f}s while held;"
                    " treating it as unconfirmed (no no-progress exit, unrealised loss held at"
                    " its last confirmed figure) until it moves"
                )
            if stale:
                stale_now.add(key)
            return replace(entry, stale=True) if stale else entry

        for sym, entry in book_data.items():
            judged = judge(sym, entry)
            if entry.siblings:
                # Each other row of the symbol (another product or exchange) is judged on its own
                # price under its own (symbol, exchange, product) key.
                judged = replace(
                    judged,
                    siblings=tuple(judge(sym, row) for row in entry.siblings),
                )
            out[sym] = judged
        for key in list(self._stale_reported):
            if key not in stale_now:
                self._stale_reported.discard(key)
                if key in present:
                    logger.info(f"{label(key)}: price is moving again; resuming normal use")
        self._price_seen = seen
        return out

    async def _check_mode_flip(self) -> None:
        """Notice a mid-session OpenAlgo mode change and log it.

        The poll loop is the only thing running continuously all session, so it is where
        this belongs. mode_guard does the comparing and the halting (and reports a flip
        exactly once); this only has to raise the alarm — see mode_guard's module docstring
        for what silently diverges when the mode changes underneath a running engine.
        """
        from signal_engine.engine import mode_guard

        new_phase = await mode_guard.check_for_flip()
        if new_phase is None:
            return
        logger.critical(f"ENTRIES HALTED: {mode_guard.halt_reason()}")

    def _log_standdown(self) -> None:
        now = time.monotonic()
        last = self._standdown_logged_at
        if last is not None and now - last < _STANDDOWN_LOG_INTERVAL_S:
            return
        self._standdown_logged_at = now
        logger.critical(
            f"OpenAlgo mode changed while the engine was running: the {len(self._positions)} "
            "position(s) opened before the change are NOT being checked (no close detection, "
            "no stop repair, no sweep). They rest on their broker stop-loss orders until "
            "OpenAlgo is switched back and the engine is restarted."
        )

    async def check_positions(self) -> None:
        """Poll all tracked positions with a single positionbook call.

        Checks: if position qty == 0 (closed by broker SL-M or TP HIT signal), update risk counters.
        TP exit is driven by TradingView TP HIT signal -> signal engine _handle_exit pipeline.

        Three guards protect against phantom/ghost closes:
          Guard 1 — min age: skip positions younger than tracker_min_position_age_seconds.
          Guard 2 — order status: if fill was never confirmed, query broker order status before
                    recording a close. Rejected/cancelled orders release the slot via record_rejection.
          Guard 3 — orphan: zero PnL + unconfirmed fill = order never traded; treat as rejection.
        """
        from signal_engine.common.config import settings as _settings

        # The square-off closes positions at the broker; if the poll saw them at qty 0 it would
        # book the same close the time exit is about to book (four real days: IOC 09-24,
        # HINDPETRO 09-29, NAUKRI 09-30, TCS 10-01), and with a ledger row per time exit that
        # is the same loss written, and taken on the risk counters, twice.
        if self._time_exit_active:
            return

        # First, before any read: after an OpenAlgo mode change every read and every order goes to
        # the other mode's pipe, so the book below would not be the book these positions live in
        # (a position open in live shows as qty 0 in the sandbox book, and would be booked closed
        # with its stop cancelled). The poll stands down. This is deliberate, not an error: it
        # returns normally and counts as a good iteration.
        await self._check_mode_flip()
        from signal_engine.engine import mode_guard

        if mode_guard.mode_halted():
            self._log_standdown()
            return

        # Before the positionbook read, so an outage that fails it still re-checks (and keeps
        # alerting about) orders left unconfirmed; the sweep needs only the order book.
        try:
            from signal_engine.engine.main import sweep_unresolved_orders

            await sweep_unresolved_orders()
        except Exception:  # noqa: BLE001 - the sweep must never break the poll
            logger.exception("Sweep of unresolved orders failed")

        self._maybe_start_orphan_check()

        await self._reconcile_stops()

        book = await fetch_positionbook()
        if book is None:
            await self._note_positionbook_failure()
            return
        await self._note_positionbook_success()

        book_data = self._mark_stale_prices(_index_positionbook(book))
        self._push_unrealised(book_data)
        closed_keys = []

        # Snapshot the position list so concurrent _handle_exit_locked unregisters
        # don't mutate the dict mid-iteration (RuntimeError on dict-size-change).
        failed_keys = []
        for key, pos in list(self._positions.items()):
            with logger.contextualize(symbol=pos.symbol):
                try:
                    if await self._check_one_position(key, pos, book_data, _settings):
                        closed_keys.append(key)
                except Exception:  # noqa: BLE001 - one position must not skip the others
                    logger.exception(f"Position check failed for {key}; continuing with the rest")
                    failed_keys.append(key)

        for key in closed_keys:
            self._positions.pop(key, None)  # another path may already have unregistered it

        await self._maybe_send_day_summary(closed_keys)
        await self._retry_missing_sl(book_data, _settings)

        # No-progress check: move SL to entry for stuck positions
        # ab_test_disable short-circuits the entire check without changing thresholds —
        # used for clean A/B comparison with the feature off.
        if (
            _settings.no_progress_enabled
            and not _settings.no_progress_ab_test_disable
            and self._positions
        ):
            await self._check_no_progress(book_data)

        if failed_keys:
            # After the whole poll ran: start() counts this poll as failed and alerts.
            raise RuntimeError(f"position check failed for {', '.join(failed_keys)}")

    async def _reconcile_stops(self) -> None:
        """Duplicate protective stops: audit the book, retry unresolved cleanup, escalate.

        The pending list lives in memory, so a restart forgets it. The audit rebuilds it from the
        order book (exact-twin stops only), at most once per _STOP_AUDIT_INTERVAL_S. Never raises:
        reconciliation trouble must not stop the poll that books closes and places exits.
        """
        try:
            await self._audit_duplicate_stops()
            await self._resolve_stray_stops()
            await resolve_pending_duplicate_stops()
            for strategy, symbol, _action in escalations():
                logger.error(
                    f"Duplicate stop cleanup for {symbol} [{strategy}] failed repeatedly; more "
                    "than one live stop may exist - check the order book"
                )
        except Exception:  # noqa: BLE001 - see docstring
            logger.exception("Protective stop reconciliation failed")

    async def _resolve_stray_stops(self) -> None:
        """Late stops of retired episodes (BUG-042 re-entry, sandbox). No read when none is watched.

        A watched key with no tracked position counts as flat only when a readable position-book
        row proves this strategy's own quantity is zero; unreadable or non-zero is not flat.
        """
        watched = stray_watch_keys()
        if not watched:
            return
        positions = {}
        for pos in self._positions.values():
            long_ = pos.direction == Direction.LONG
            trigger = (
                round_to_tick(pos.sl, "up" if long_ else "down") if pos.sl and pos.sl > 0 else 0.0
            )
            positions[_stop_key(pos)] = PositionStop(
                owner=getattr(pos, "entry_order_id", "") or "",
                quantity=int(pos.quantity),
                trigger=trigger,
                sl_order_id=pos.sl_order_id or "",
            )
        flat = set()
        for key, (exchange, product) in watched.items():
            if key in positions:
                continue
            strategy, symbol, _action = key
            own = await self.fetch_own_position_proven(symbol, strategy, exchange, product)
            if own == 0:
                flat.add(key)
        await resolve_stray_stops(positions=positions, flat=flat)

    async def _audit_duplicate_stops(self) -> None:
        now = time.monotonic()
        if self._last_stop_audit is not None and now - self._last_stop_audit < _STOP_AUDIT_INTERVAL_S:
            return
        self._last_stop_audit = now
        book = await fetch_orderbook()
        if book is None:
            return
        tracked = {
            (pos.strategy.upper(), pos.symbol.upper(), "SELL" if pos.direction == Direction.LONG else "BUY"):
                pos.sl_order_id
            for pos in self._positions.values()
            if pos.sl_order_id
        }
        for key in flag_duplicate_stop_groups(book, keep_ids=tracked):
            logger.warning(f"Duplicate protective stops found on the order book for {key[1]} [{key[0]}]")
        await self._release_dead_stops(book)

    async def _release_dead_stops(self, book: list) -> None:
        """A tracked stop the broker shows rejected or cancelled protects nothing (E-14).

        The stop id is cleared so the missing-stop retry places a new one on its next pass, and
        the operator is told. Acts only on an explicit rejected / cancelled row for the tracked
        order id: a stop absent from the book, or complete (it filled, so the close detection
        owns it), is left alone. A position with an exit running is skipped, because the exit
        cancels its own stop on purpose.
        """
        status_by_id: dict[str, str] = {}
        for row in book or []:
            if isinstance(row, dict):
                oid = str(row.get("orderid") or row.get("order_id") or "")
                if oid:
                    status_by_id[oid] = str(
                        row.get("order_status") or row.get("status") or ""
                    ).strip().lower()
        for key, pos in list(self._positions.items()):
            if not pos.sl_order_id or pos.exit_pending or pos.claimed_exit:
                continue
            if pos.time_exit_left_open or key in self._square_off_orders:
                # The time exit cancelled this stop on purpose and its close may still land: a
                # new stop beside that close could open a reversed position.
                continue
            if order_reconcile.get_uncertain(pos.strategy, pos.symbol) is not None:
                continue
            status = status_by_id.get(pos.sl_order_id, "")
            if status not in _DEAD_STOP_STATUSES:
                continue
            logger.critical(
                f"{key}: its stop {pos.sl_order_id} is {status} at the broker; the position has "
                "no working stop, so a new one will be placed"
            )
            pos.sl_order_id = ""
            pos.sl_retry_count = 0
            pos.last_sl_retry_at = None

    async def _retry_missing_sl(self, book_data: dict, _settings) -> None:
        """Re-attempt SL placement for positions whose initial bracket exhausted.

        _place_entry_bracket's 5-attempt retry (executor.place_sl_order) runs its whole
        window in a few seconds — too fast to outlast a broker-side rate-limit window
        (e.g. Flattrade's per-minute cap). 2026-09-24: JIOFIN's second entry hit exactly
        that and was left with sl_order_id="" for the rest of the session, with nothing
        ever retrying it again. This piggybacks on the poll loop's existing 5s cadence to
        keep trying — cooled down per position so it doesn't hammer the API every cycle,
        and capped so a genuinely broken broker connection still surfaces as an alert
        instead of retrying forever.
        """
        if not _settings.bracket_enabled:
            return
        now = datetime.now(IST)
        for key, pos in list(self._positions.items()):
            if pos.sl_order_id or pos.exit_pending or pos.quantity <= 0:
                continue
            if not pos.product:
                log_unknown_product_once(pos, "stop retry")
                continue
            if pos.product == "CNC" and not getattr(_settings, "bracket_cnc_sl_enabled", False):
                continue  # the strategy's CNC stop configuration says no stop for a CNC leg
            if pos.time_exit_left_open and _before_failsafe_window_end():
                # The time exit left it open on purpose: only the 14:55 square-off acts on it, and
                # a stop placed in between would race that square-off. Retries resume at 15:00.
                continue
            if order_reconcile.get_uncertain(pos.strategy, pos.symbol) is not None:
                continue  # an order for this position is unconfirmed: a stop now could reverse it
            entry = _entry_for_position(book_data, pos)
            if entry is None or entry.quantity == 0:
                continue  # not confirmed open yet, or already closed — nothing to protect
            exhausted = pos.sl_retry_count >= _settings.bracket_max_sl_reretries
            if pos.last_sl_retry_at is not None:
                elapsed = (now - pos.last_sl_retry_at).total_seconds()
                interval = (
                    _UNPROTECTED_SLOW_CYCLE_S if exhausted else _settings.bracket_sl_reretry_interval_seconds
                )
                if elapsed < interval:
                    continue

            if exhausted:
                # Retries are exhausted but the position is still open and unprotected: it stays
                # under watch. Reconcile first (a late submission may have landed), then run one
                # more bounded cycle, alerting each time it is still unprotected.
                pos.last_sl_retry_at = now
                if await self._adopt_late_stop(key, pos):
                    continue
            else:
                pos.sl_retry_count += 1
                pos.last_sl_retry_at = now
            with logger.contextualize(symbol=pos.symbol):
                logger.info(
                    f"Retrying missing SL for {key} "
                    f"(re-attempt {pos.sl_retry_count}/{_settings.bracket_max_sl_reretries}"
                    f"{', slow cycle' if exhausted else ''})"
                )
                result = await place_sl_order(
                    symbol=pos.symbol,
                    exchange=pos.exchange,
                    direction=pos.direction,
                    quantity=pos.quantity,
                    sl_price=pos.sl,
                    product=pos.product,
                    strategy_tag=pos.strategy,
                    owner=getattr(pos, "entry_order_id", ""),
                    reconcile=True,  # BUG-059 quantity guard (sandbox only)
                )
                if result.status == OrderStatus.SUCCESS:
                    pos.sl_order_id = result.order_id
                    self._track_kept_level(pos, result.order_id)
                    logger.info(f"SL re-placed for {key}: id={result.order_id}")
                elif result.message == HOLD_MESSAGE:
                    # Nothing was sent: an earlier submission is still unresolved. That is not a
                    # failed re-attempt, so it must not use one up.
                    if not exhausted:
                        pos.sl_retry_count -= 1
                elif pos.sl_retry_count >= _settings.bracket_max_sl_reretries:
                    logger.error(
                        f"SL re-retry exhausted for {key} after "
                        f"{pos.sl_retry_count} attempts — still unprotected"
                    )
                    reason = (
                        f"re-retry exhausted after {pos.sl_retry_count} attempts: {result.message}"
                        if not exhausted
                        else f"STILL UNPROTECTED after {pos.sl_retry_count} attempts, "
                        f"retrying every {_UNPROTECTED_SLOW_CYCLE_S:.0f}s: {result.message}"
                    )
                    logger.error(f"SL FAILED | {pos.symbol} [{pos.strategy}]: {reason}")

    async def _adopt_late_stop(self, key: str, pos) -> bool:
        """Reconcile only: adopt a stop that landed after every submission looked unresolved."""
        try:
            found = await adopt_resting_stop(
                symbol=pos.symbol,
                exchange=pos.exchange,
                direction=pos.direction,
                quantity=pos.quantity,
                sl_price=pos.sl,
                product=pos.product,
                strategy_tag=pos.strategy,
                fetch_book=fetch_orderbook,
                owner=getattr(pos, "entry_order_id", ""),
                reconcile=True,  # BUG-059 quantity guard (sandbox only)
            )
        except Exception:  # noqa: BLE001 - recovery must never break the poll
            logger.exception(f"{key}: reconcile-only stop adoption failed")
            return False
        if found is None:
            return False
        pos.sl_order_id = found.order_id
        self._track_kept_level(pos, found.order_id)
        logger.info(f"SL adopted for {key}: id={found.order_id}")
        return True

    @staticmethod
    def _track_kept_level(pos, order_id: str) -> None:
        """BUG-059 (sandbox only): the executor kept a stop already working at another level
        instead of sending one at pos.sl. pos.sl follows the stop that actually protects."""
        level = adopted_stop_level(order_id)
        if level is not None:
            logger.warning(
                f"{pos.symbol} [{pos.strategy}]: protected by the working stop at {level:.2f}"
            )
            pos.sl = level

    async def _check_one_position(self, key: str, pos, book_data: dict, _settings) -> bool:
        """Evaluate one tracked position. True if its tracker entry should be removed."""
        # Race guard: if a concurrent exit handler already removed/replaced this
        # position, skip — it's already been accounted for via record_close.
        if self._positions.get(key) is not pos:
            return False

        entry = _entry_for_position(book_data, pos)
        qty = entry.quantity if entry else 0
        if entry is not None:
            pos.absent_polls = 0  # the book shows this position again
        if qty != 0:
            if not pos.ever_seen_nonzero_qty:
                pos.ever_seen_nonzero_qty = True
            return await self._book_shared_symbol_stop_fill(key, pos, entry, _settings)

        age = datetime.now(IST) - pos.entry_time
        if self._position_too_young(key, age, _settings):
            return False

        # One close, one booking (I2). An exit handler (a signal exit, an SL-hit reconcile or a
        # no-progress exit) that already owns this position will book its close, and its own
        # booking awaits leave the position registered at qty 0 for a moment. Booking it here too
        # wrote the same close twice (KOTAKBANK 2026-10-05: rows TP1 and SL, +1,915.95 twice, two
        # record_close calls). The check and the set are one synchronous step and come before the
        # fill verification, so no handler can slip in during its awaits. Marking the position
        # also makes a late signal exit stand down instead of selling a position that is flat.
        if pos.exit_pending:
            return False
        pos.exit_pending = True
        closed = False
        try:
            verdict = await self._verify_unconfirmed_fill(
                key, pos, age, _settings, absent=entry is None
            )
            if verdict == _FILL_ORPHANED:
                closed = True
            elif verdict != _FILL_WAIT:
                # A missing row is not proof of a close; this read is inside the claim so a
                # signal exit cannot start between the proof and the booking.
                if entry is None and not await self._absent_row_proven_flat(key, pos):
                    return False
                held_exit = await self._adopt_held_exit_id(key, pos)
                closed = await self._book_broker_close(key, pos, age, _settings, entry)
                if closed and held_exit is not None:
                    # The close is booked under the exit's own id: the hold has nothing left to
                    # settle. Identity check: a path that replaced the hold meanwhile keeps it.
                    if order_reconcile.get_uncertain(pos.strategy, pos.symbol) is held_exit:
                        order_reconcile.clear_uncertain(pos.strategy, pos.symbol)
            return closed
        finally:
            if closed:
                # Remove it now, not after the whole poll loop: a time exit or a signal exit
                # starting in between must not find a booked position still registered.
                self._positions.pop(key, None)
            else:
                pos.exit_pending = False

    async def _adopt_held_exit_id(self, key: str, pos):
        """Name the closing order of a leg whose full exit is held unconfirmed (BUG-001).

        The exit path cancels the stop and sends a MARKET exit. When that exit is not confirmed
        in time it is held (order_reconcile) and the stop's id stays in pos.sl_order_id. The
        position can then close at the broker before the sweep has settled the hold, and the
        close would be booked under that cancelled stop (10 of 56 exits on 2026-11-25, 10 of 53
        on 2026-11-26). So read the order book for the held exit, as the sweep does, and when a
        completed copy is there, record its id in pos.exit_order_id. Returns the hold when the
        id was adopted, else None: the close is then booked as before, under the stop.

        The id goes to the EXIT row only. pos.sl_order_id still names the stop, so the stop
        status read, the cancel, the fill-price source and the close label (TIME, SQUAREOFF, SL
        from _closing_label) are exactly what they were. Writing the exit's id into sl_order_id
        would make _record_closed_trade read it as a filled stop and label every unclaimed
        hold (a time exit left open, a bad-fill close) "SL".

        Records the id only. No order is sent, cancelled or skipped, and the close is still
        decided from the broker's flat position.
        """
        pending = order_reconcile.get_uncertain(pos.strategy, pos.symbol)
        if pending is None or pending.kind != "EXIT":
            return None
        if pending.since.date() != datetime.now(IST).date() or pending.quantity < pos.quantity:
            return None  # a stale hold, or a partial exit: its id never closes the position
        try:
            result = await order_reconcile.reconcile_timed_out_order(
                symbol=pending.symbol, action=pending.action, quantity=pending.quantity,
                since=pending.since, fetch_orderbook=fetch_orderbook, attempts=1, delay=0.0,
                strategy=pending.strategy,
                exclude=frozenset(db.fetch_order_ids_today(pending.symbol)),
            )
        except Exception:
            logger.exception(f"{key}: could not read the order book for its held exit")
            return None
        if result.outcome != order_reconcile.FILLED or not result.order_id or result.duplicate_ids:
            return None  # not proven, or duplicate copies: the sweep handles those
        if order_reconcile.get_uncertain(pos.strategy, pos.symbol) is not pending:
            return None  # the sweep or a signal path settled the hold while the book was read
        if self._positions.get(key) is not pos:
            return None
        pos.exit_order_id = result.order_id
        logger.info(
            f"{key}: closed at the broker by its held exit {result.order_id}; booking the close "
            "under that order, not the cancelled stop"
        )
        return pending

    async def _book_shared_symbol_stop_fill(self, key: str, pos, entry, _settings) -> bool:
        """Book a leg whose own stop filled although the symbol's net quantity is not zero (E-08).

        Two strategies holding one symbol share one broker row, so one leg's stop filling leaves
        the row non-zero and the quantity test above never sees the close. Here the stop's own
        status decides, read at most every _SHARED_STOP_CHECK_S per leg. Only a stop that is
        complete with a readable fill books; the leg's P&L then comes from that fill, never from
        the shared row. True if the tracker entry should be removed.
        """
        if not pos.sl_order_id or pos.exit_pending or pos.quantity <= 0:
            return False
        if not any(
            other is not pos
            and (other.symbol, other.exchange, other.product)
            == (pos.symbol, pos.exchange, pos.product)
            for other in self._positions.values()
        ):
            return False
        now = time.monotonic()
        last = self._shared_stop_checked.get(key)
        if last is not None and now - last < _SHARED_STOP_CHECK_S:
            return False
        self._shared_stop_checked[key] = now
        if await fetch_order_fill_price(pos.sl_order_id, pos.strategy, max_attempts=1) is None:
            return False
        if self._positions.get(key) is not pos or pos.exit_pending:
            return False
        pos.exit_pending = True
        closed = False
        try:
            age = datetime.now(IST) - pos.entry_time
            logger.info(f"{key}: its stop {pos.sl_order_id} filled while another strategy still holds the symbol")
            closed = await self._book_broker_close(key, pos, age, _settings, entry)
            return closed
        finally:
            if closed:
                self._positions.pop(key, None)
            else:
                pos.exit_pending = False

    async def _absent_row_proven_flat(self, key: str, pos) -> bool:
        """True only when the closing order has executed. An absent row is UNKNOWN, not flat.

        Flattrade maps any failed PositionBook reply to an empty list returned as success
        (broker/flattrade/mapping/order_data.py), so the engine cannot tell a failed read from an
        empty book. The sandbox drops a row closed at exactly zero P&L. A missing row can be a
        real close in both modes and a failed read in one, so the order that closes the position
        (its tracked stop, or the exit order the engine sent) decides. Without that proof the
        stop is not cancelled, nothing is booked and the position stays tracked.
        """
        status = ""
        if pos.sl_order_id:
            status = (await fetch_order_status(pos.sl_order_id, pos.strategy)).lower()
        if status in ("complete", "filled"):
            pos.absent_polls = 0
            return True
        await self._count_absent_unknown(
            key,
            pos,
            f"its closing order {pos.sl_order_id or '(none)'} is not proven executed "
            f"(status={status!r}); keeping the position and its stop",
            f"{pos.symbol} [{pos.strategy}] is not in the position book and has no stop-loss "
            "order on record. The engine is keeping the position. Check the position book and "
            "protect the position by hand if it is still open."
            if not pos.sl_order_id
            else f"{pos.symbol} [{pos.strategy}] is not in the position book, and its closing "
            "order has not executed. The engine is keeping the position. Check the position "
            "book and the order book.",
        )
        return False

    async def _count_absent_unknown(self, key: str, pos, log_detail: str, alert_text: str) -> None:
        """Bookkeeping for an absent row that is UNKNOWN: count it, warn (rate-limited), alert."""
        pos.absent_polls += 1
        if self._should_log_debug(key, "absent_unknown", interval_sec=60):
            logger.warning(
                f"check_positions: {key} has no row in the position book and {log_detail} "
                f"({pos.absent_polls} polls)"
            )
        if pos.absent_polls >= _ABSENT_ALERT_POLLS:
            now = time.monotonic()
            last = pos.absent_alerted_at
            if last is None or now - last >= _ABSENT_ALERT_REPEAT_S:
                pos.absent_alerted_at = now
                self._log_poll_alert("position_absent_unproven", alert_text)

    def _position_too_young(self, key: str, age: timedelta, _settings) -> bool:
        """Guard 1 — a freshly registered position showing qty=0 is usually positionbook lag.

        Not a genuine SL hit in the first few seconds.
        """
        if age >= timedelta(seconds=_settings.tracker_min_position_age_seconds):
            return False
        if self._should_log_debug(key, "age", interval_sec=30):
            logger.debug(
                f"check_positions: {key} age={age.total_seconds():.0f}s < "
                f"min={_settings.tracker_min_position_age_seconds}s — skipping"
            )
        return True

    async def _verify_unconfirmed_fill(
        self, key: str, pos, age: timedelta, _settings, absent: bool = False
    ) -> str:
        """Guard 2 — verify the entry order actually traded before recording a close.

        A rejected order never appears in positionbook; without this check the tracker
        would invent a phantom closed trade at entry price with 0 PnL.

        `absent` is True when the position book has no row at all for this position (as opposed
        to a row at quantity 0).

        Returns _FILL_PROCEED, _FILL_WAIT, or _FILL_ORPHANED.
        """
        if not (pos.fill_price == 0.0 and pos.entry_order_id):
            return _FILL_PROCEED

        order_status = await fetch_order_status(pos.entry_order_id, pos.strategy)
        status_lower = order_status.lower()

        if status_lower in ("rejected", "cancelled", "cancel"):
            # A cancelled order can carry a partial fill: read the filled quantity BEFORE calling
            # the entry an orphan. Unreadable or > 0 is never released (real or unknown exposure).
            filled = await self._entry_filled_quantity(pos)
            # BUG-084 round 4: an exact zero also reads the stop's fill (check (a), one extra read,
            # only here); a confirmed stop fill contradicts the zero, so nothing is released.
            if filled == 0 and await self._refuse_contradicted_zero(key, pos, order_status=status_lower):
                return _FILL_WAIT  # a zero fill contradicted by stop filled / seen open: nothing released
            if filled is None or filled > 0:
                flag_entry_exposure(pos.symbol, getattr(pos, "exchange", "") or _cfg.exchange)
                if self._should_log_debug(key, "cancel_fill_unread", interval_sec=600):
                    logger.critical(
                        f"check_positions: {key} entry order {pos.entry_order_id} is {status_lower} but its "
                        f"filled quantity is {'unreadable' if filled is None else filled}: NOT releasing the "
                        f"slot; check the broker position by hand; {describe_kept_stop(pos.sl_order_id)}"
                    )
                return _FILL_WAIT
            logger.warning(
                f"check_positions: {key} order {pos.entry_order_id} "
                f"was {status_lower} — releasing slot without recording trade"
            )
            await self._release_orphan(key, pos, f"order {status_lower} by broker")
            return _FILL_ORPHANED

        if status_lower in ("complete", "filled"):
            # order traded, position now closed (e.g. instant SL) — normal close processing.
            # Record the fill so Guard 3 does not read a break-even close (zero P&L) as an orphan.
            if pos.fill_price == 0.0:
                pos.fill_price = (
                    await fetch_order_fill_price(pos.entry_order_id, pos.strategy, max_attempts=1)
                    or pos.entry_price
                )
            return _FILL_PROCEED

        if age < timedelta(minutes=_settings.tracker_guard2_timeout_minutes):
            # Pending, unknown, or API error — wait for next poll cycle.
            # Throttled: poll runs every 5s but we only need periodic
            # visibility into stuck positions (not every cycle).
            if self._should_log_debug(key, "poll_wait", interval_sec=60):
                logger.debug(
                    f"check_positions: {key} order status={order_status!r} "
                    f"positionbook not yet updated — waiting "
                    f"(age={age.total_seconds() / 60:.0f}min)"
                )
            return _FILL_WAIT

        return await self._resolve_stuck_order(key, pos, age, order_status, absent)

    async def _entry_filled_quantity(self, pos) -> int | None:
        """The filled quantity the broker's order book shows for this entry order, or None.

        None = book unreadable, order not on it, or the quantity unreadable. Never read as zero.
        """
        book = await fetch_orderbook()
        if not isinstance(book, list):
            return None
        for row in book:
            if isinstance(row, dict) and str(row.get("orderid") or row.get("order_id") or "") == str(
                pos.entry_order_id
            ):
                return order_reconcile.read_filled_quantity(row)
        return None

    async def _resolve_stuck_order(
        self, key: str, pos, age: timedelta, order_status: str, absent: bool = False
    ) -> str:
        """Decide the fate of an order whose status never resolved within the timeout.

        With no book row at all (`absent`) an unreadable or non-final entry status is UNKNOWN: a
        broker outage gives exactly an empty book and blank statuses. The position is then kept,
        not released as an orphan (only an explicit rejected / cancelled status does that, above).
        """
        if pos.ever_seen_nonzero_qty:
            # Positionbook previously confirmed qty > 0, so the order DID fill.
            # The orderstatus API is unreliable (intermittent 500s / empty responses),
            # but the fill is proven. Use signal entry price as fill fallback so
            # Guard 3 (zero-PnL orphan check) doesn't misfire on break-even closes.
            logger.warning(
                f"check_positions: {key} order status={order_status!r} unresolved "
                f"after {age.total_seconds() / 60:.0f}min but position was confirmed "
                "in positionbook — processing as real close (not orphan)"
            )
            pos.fill_price = pos.entry_price
            return _FILL_PROCEED

        # Never appeared in positionbook with qty > 0 — order never filled.
        if absent:
            await self._count_absent_unknown(
                key,
                pos,
                f"its entry order {pos.entry_order_id} is not confirmed "
                f"(status={order_status!r}); keeping the position and its stop",
                f"{pos.symbol} [{pos.strategy}] is not in the position book and the broker "
                "has not confirmed its entry order. The engine is keeping the position and "
                "its stop in place. Check the position book and the order book.",
            )
            return _FILL_WAIT
        logger.error(
            f"check_positions: {key} order status={order_status!r} still unresolved "
            f"after {age.total_seconds() / 60:.0f}min and never seen in positionbook "
            "— treating as orphaned rejection, releasing slot"
        )
        await self._release_orphan(
            key,
            pos,
            f"order status={order_status!r} unresolved after {age.total_seconds() / 60:.0f}min, "
            "never seen in positionbook",
        )
        return _FILL_ORPHANED

    async def _release_orphan(self, key: str, pos, reason: str) -> None:
        """Cancel any orphaned SL, release the risk slot, flag the trade record, and log it.

        "No trade recorded" here means the tracker stops managing the position - but
        db.save() already wrote an entry row optimistically at order-placement time, and this
        is the exact moment the engine learns that row's outcome cannot be trusted (2026-09-09:
        this is precisely how HINDALCO's phantom fill happened - a broker outage left the order
        stuck, this path fired, and nothing marked the already-written row as suspect). Flag it
        so fetch_clean_trades() excludes it from analysis without deleting the record itself.
        """
        if pos.sl_order_id:
            await cancel_order(pos.sl_order_id, pos.strategy)
            logger.info(f"check_positions: cancelled orphaned SL {pos.sl_order_id} for {key}")
        self._risk_engine.record_rejection(strategy=pos.strategy, symbol=pos.symbol)
        if pos.entry_order_id:
            from signal_engine.engine import db

            db.flag_data_quality(pos.entry_order_id, db.DATA_QUALITY_EXECUTION_ISSUE, reason)
        logger.error(
            f"ORPHANED POSITION {key}: {pos.direction.value} entry {pos.entry_order_id or '-'} "
            f"released, no trade recorded: {reason}"
        )

    async def _entry_book_status(self, pos) -> str:
        """The order-book status text of the entry order ('' when unreadable or absent)."""
        book = await fetch_orderbook()
        if isinstance(book, list):
            for row in book:
                if isinstance(row, dict) and str(row.get("orderid") or row.get("order_id") or "") == str(
                    pos.entry_order_id
                ):
                    return str(row.get("order_status") or row.get("status") or "").strip().lower()
        return ""

    async def _refuse_contradicted_zero(
        self, key: str, pos, stop_filled: bool | None = None, order_status: str | None = None
    ) -> bool:
        """BUG-084 round 3: an entry that reads exactly 0 filled but whose stop filled (a), whose
        order is complete (b) or whose position was seen open (c) is contradictory evidence.

        True = refused: nothing released, booked or cancelled, the (exchange, symbol) kept in the
        unresolved registry, one rate-limited CRITICAL. False = no contradiction (pure zero).
        `stop_filled` / `order_status` are used when the caller already knows them.
        """
        found = []
        # BUG-084 round 5: only a stop POSITIVELY reported cancelled / rejected / expired lets a
        # zero fill be released. Filled, unreadable (failed read, non-success reply), pending or
        # ambiguous (complete with no average price) all keep the entry. An entry with NO stop
        # order id (never placed) has nothing to read: it keeps the old genuine-zero release.
        if stop_filled is None and pos.sl_order_id:
            stop_status = str(await fetch_order_status(pos.sl_order_id, pos.strategy) or "").strip().lower()
            if stop_status in ("cancelled", "canceled", "cancel", "rejected", "expired"):
                stop_filled = False  # confirmed not filled
            elif stop_status == "complete":
                price = await fetch_order_fill_price(pos.sl_order_id, pos.strategy, max_attempts=1)
                if price is not None:
                    stop_filled = True
                else:
                    found.append(
                        f"(a) the protective stop {pos.sl_order_id} status is ambiguous "
                        "(complete with no average price)"
                    )
            else:
                state = "unreadable" if not stop_status else f"pending or not terminal ({stop_status})"
                found.append(
                    f"(a) the protective stop {pos.sl_order_id} status is {state}: it cannot be confirmed "
                    "not filled"
                )
        if stop_filled:
            found.append(f"(a) the protective stop {pos.sl_order_id} is confirmed filled")
        if order_status is None:
            order_status = await self._entry_book_status(pos)
        if order_status in ("complete", "completed", "filled"):
            found.append(f"(b) the entry order status is {order_status} while its filled quantity reads 0")
        if pos.ever_seen_nonzero_qty:
            found.append("(c) the position was previously observed with a nonzero quantity")
        if not found:
            return False
        flag_entry_exposure(pos.symbol, getattr(pos, "exchange", "") or _cfg.exchange)
        if self._should_log_debug(key, "zero_fill_contradiction", interval_sec=600):
            logger.critical(
                f"check_positions: {key} entry order {pos.entry_order_id} filled quantity 0 "
                f"(book status {order_status or 'unreadable'}) but the evidence contradicts it: "
                f"{'; '.join(found)}. NOT releasing as an orphan, nothing booked or cancelled; the "
                "(exchange, symbol) stays in the unresolved registry; operator reconciliation is "
                f"required; {describe_kept_stop(pos.sl_order_id)}"
            )
        return True

    async def _book_broker_close(
        self, key: str, pos, age: timedelta, _settings, book_entry=None
    ) -> bool:
        """Book a broker-side close. True if the tracker entry should be removed.

        P&L comes from the BROKER'S OWN per-symbol realised figure when the positionbook
        reports one. It used to come only from a portfolio-level delta
        (fetch_realised_pnl() - _last_realised_pnl), which is correct for exactly one close
        per poll cycle and wrong for every close that shares one: the first booked absorbed
        the whole delta and the rest got nothing. On 2026-09-11 ADANIENSOL was booked at
        +897.40 and ADANIENT at +0.00 in the same second, when the broker's own figure for
        ADANIENSOL was -197.20. The portfolio delta remains the fallback for brokers that
        report no per-symbol number.
        """
        async with self._pnl_lock:
            # Re-check under the lock: a concurrent _handle_exit_locked path may have
            # already recorded this close (SL HIT reconcile, TP exit). If so, skip
            # to avoid double record_close / phantom zero-PnL trade record.
            if self._positions.get(key) is not pos:
                return False
            if pos.fill_price == 0.0 and pos.realized_pnl == 0.0 and pos.entry_order_id:
                # BUG-084: an entry whose fill is unproven. Read the filled quantity BEFORE the
                # realised baseline moves or any close is booked: with another strategy closing
                # the same symbol the book's P&L is not this entry's. A kept entry changes nothing.
                filled = await self._entry_filled_quantity(pos)
                if filled is None:
                    flag_entry_exposure(pos.symbol, getattr(pos, "exchange", "") or _cfg.exchange)
                    if self._should_log_debug(key, "guard3_fill_unresolved", interval_sec=600):
                        logger.critical(
                            f"check_positions: {key} closed in the book with an unconfirmed fill, entry order "
                            f"{pos.entry_order_id} filled quantity {describe_entry_fill(filled)}: "
                            "NOT releasing as an orphan, nothing retried or resent; the (exchange, symbol) "
                            "stays in the unresolved registry. Check the broker position by hand; "
                            f"{describe_kept_stop(pos.sl_order_id)}"
                        )
                    return False
                if filled > 0:
                    # The entry DID fill (proven by the order book): book the close normally,
                    # with the signal price as the fill fallback (as _resolve_stuck_order does).
                    pos.fill_price = pos.entry_price
                else:
                    # Readable exact zero. If other evidence contradicts it (stop filled, order
                    # complete, position seen open) it is NOT proof: keep everything.
                    if await self._refuse_contradicted_zero(key, pos):
                        return False
                    # Uncontradicted exact zero: the entry never filled. Release it, book no P&L.
                    logger.warning(
                        f"check_positions: {key} entry order {pos.entry_order_id} filled quantity 0 "
                        "- orphan position. Releasing slot."
                    )
                    await self._release_orphan(key, pos, "entry order filled quantity 0")
                    return True
            portfolio_delta, current_realised = await self._advance_realised_baseline()

        per_symbol = book_entry.realised if book_entry is not None else None
        ltp = book_entry.ltp if book_entry is not None else None
        # ANALYZE mode: the sandbox sets a fully-closed position's ltp to its own execution
        # price on both an order-driven close and an expiry settlement
        # (sandbox/execution_engine.py's "Position closed completely" branches;
        # sandbox/position_manager.py's settlement_price assignment), and MTM never overwrites
        # it afterward for a qty=0 position - so a price-derived delta is available and
        # reliable on every ordinary ANALYZE close, not only ones with prior partial-exit
        # history. (The `ltp and` guard below still protects against a future settlement
        # path that doesn't set it, should one ever be added.) This matters because the
        # sandbox's own "realised" bookkeeping
        # has its own confirmed bug independent of partial exits - BREAKOUT/TCS closed
        # 2026-09-25 with no partial-exit history and the sandbox's figure was -578.00 against
        # -821.60 true from the actual booked fills (see docs/strategy-daily-performance.md's
        # 2026-09-25 entry). LIVE mode's ltp is a real broker's last TRADED market price (see
        # broker/flattrade/mapping/order_data.py's "lp" mapping) - NOT a guarantee of the
        # closing order's own fill price - so live mode keeps trusting the broker's own
        # realised figure below, unchanged.
        sandbox_mode = self._trade_mode_for_db() == "analyze"
        base_fill = pos.fill_price if pos.fill_price > 0 else pos.entry_price
        # Best source: the stop order's OWN confirmed fill. The position book's ltp is per
        # symbol and the broker nets across strategies, so with two strategies on one symbol it
        # can be the other one's execution price.
        sl_fill = None
        if pos.sl_order_id and base_fill > 0:
            sl_fill = await fetch_order_fill_price(pos.sl_order_id, pos.strategy, max_attempts=1)
        if sl_fill is not None:
            pnl_delta = leg_pnl(pos.direction, base_fill, sl_fill, pos.quantity)
            logger.info(
                f"{key}: stop order {pos.sl_order_id} filled at {sl_fill:.2f} - "
                f"pnl_delta {pnl_delta:,.2f} from the order's own fill"
            )
        elif ltp and (pos.realized_pnl != 0.0 or sandbox_mode):
            # This position already has partial-exit P&L booked in pos.realized_pnl (main.py
            # tracks each partial leg's delta from its own confirmed fill price). The broker's
            # per-symbol "realised" figure is NOT reliably an incremental delta for just the
            # final leg on top of that - confirmed 2026-09-21: for BHARTIARTL it produced
            # 859.50 (correct, from the two partials) + 718.80 ("realised") = 1578.30 booked,
            # against 1382.40 true from the broker's own fills - and the broker's own
            # today_realized_pnl for that position independently landed on neither number
            # either, so it isn't safe to treat as a source of truth once a position has
            # partial-exit history. Compute the final leg's delta from price instead of
            # trusting the broker's stateful realised-pnl bookkeeping at all.
            base_price = pos.fill_price if pos.fill_price > 0 else pos.entry_price
            pnl_delta = (
                (ltp - base_price) if pos.direction == Direction.LONG else (base_price - ltp)
            ) * pos.quantity
            logger.debug(
                f"{key}: deriving pnl_delta from price (ltp={ltp:.2f}) instead of the "
                f"broker/sandbox's realised figure ({per_symbol}) - "
                f"{'partial-exit history present' if pos.realized_pnl != 0.0 else 'analyze mode'}"
            )
        else:
            pnl_delta = portfolio_delta if per_symbol is None else per_symbol
            if sandbox_mode and not ltp:
                # The one case the ANALYZE-mode price-derivation above cannot cover: the
                # sandbox reported quantity=0 with no (or zero) ltp, so there is no execution
                # price to derive from - this falls back to the sandbox's own "realised"
                # figure, which is exactly the unreliable source the fix above exists to
                # avoid. Should not happen on an ordinary close (see the comment above this
                # branch) - logged at WARNING, not DEBUG, so it doesn't reproduce the
                # BREAKOUT/TCS incident silently if it ever does.
                logger.warning(
                    f"{key}: ANALYZE mode but the sandbox reported no ltp (closing execution "
                    f"price) - falling back to its realised figure ({per_symbol}), which is "
                    "not reliably correct (see the 2026-09-25 BREAKOUT/TCS incident this "
                    "branch normally avoids)"
                )
            elif per_symbol is None:
                logger.debug(
                    f"{key}: broker reported no per-symbol realised P&L - falling back to the "
                    f"portfolio delta ({portfolio_delta:,.2f})"
                )

        # Guard 3: Orphan detection — zero PnL with unconfirmed fill.
        # This fires when Guard 2's order-status API call was unavailable (API error) but
        # the broker also shows 0 PnL, indicating the order never actually traded.
        if pnl_delta == 0.0 and pos.fill_price == 0.0 and pos.realized_pnl == 0.0:
            # BUG-084: zero P&L with no confirmed fill is NOT proof the order never traded. A
            # cancelled / rejected order can carry a partial fill and the book can be unreadable:
            # read the order's filled quantity first. Only a readable exact zero is an orphan.
            filled = await self._entry_filled_quantity(pos) if pos.entry_order_id else None
            if filled == 0 and await self._refuse_contradicted_zero(
                key, pos, True if sl_fill is not None else None
            ):
                return False
            if filled != 0:
                flag_entry_exposure(pos.symbol, getattr(pos, "exchange", "") or _cfg.exchange)
                if self._should_log_debug(key, "guard3_fill_unresolved", interval_sec=600):
                    logger.critical(
                        f"check_positions: {key} zero PnL delta with unconfirmed fill, entry order "
                        f"{pos.entry_order_id or '(none)'} filled quantity {describe_entry_fill(filled)}: "
                        "NOT releasing as an orphan, nothing retried or resent; the (exchange, symbol) "
                        "stays in the unresolved registry. Check the broker position by hand; "
                        f"{describe_kept_stop(pos.sl_order_id)}"
                    )
                return False
            logger.warning(
                f"check_positions: {key} — zero PnL delta with unconfirmed fill "
                "(orphan position, likely broker rejection). Releasing slot."
            )
            await self._release_orphan(key, pos, "zero PnL delta with unconfirmed fill")
            return True

        self._risk_engine.record_close(pnl_delta, strategy=pos.strategy, symbol=pos.symbol)
        try:
            await self._record_closed_trade(key, pos, age, pnl_delta, _settings)
        except Exception:
            # The close is already counted. Returning False here would make the next poll
            # count it again (the loss added twice, open_positions decremented twice).
            logger.exception(f"{key}: close counted but the trade record could not be saved")
            self._log_poll_alert(
                "close_record_failed",
                f"{pos.symbol} [{pos.strategy}] closed and its result was counted, but the "
                "trade record could not be fully saved. Check today's trades for this position.",
            )
        return True

    async def _cancel_untracked_stops(self, key: str, pos):
        """Cancel any live protective order of this strategy on the symbol, tracked or not.

        A timed-out stop request can land late and leave a twin the tracker never heard of
        (HINDALCO 2026-10-14: it fired on a flat position and opened a 319 short). Never raises:
        a sweep failure must not block booking a close or sending an exit. Returns the sweep,
        or None when it raised.
        """
        action = "SELL" if pos.direction == Direction.LONG else "BUY"
        try:
            sweep = await cancel_live_protective_orders(
                pos.symbol, pos.strategy, action, fetch_book=fetch_orderbook, cancel=cancel_order
            )
        except Exception:
            logger.exception(f"{key}: protective order sweep raised")
            return None
        if sweep.confirmed_cancelled:
            logger.warning(
                f"{key}: untracked live stop(s) {list(sweep.confirmed_cancelled)} confirmed cancelled "
                "by the order book"
            )
        if not sweep.clear:
            logger.error(
                f"{key}: cannot verify no live stop remains (readable={sweep.readable}, "
                f"unresolved={list(sweep.unresolved)}, cancel requested for {list(sweep.cancelled)})"
            )
        return sweep

    async def _closing_label(self, key: str, pos, sl_filled: bool, stop_status: str = "") -> str:
        """The label of the order that closed a position the poll found flat (BUG-034).

        SL only when this tracker's own stop is complete. TIME when its own time-exit order is
        complete: the order id recorded in _square_off_orders, or, when that exit came back
        unconfirmed and no id was recorded, a complete order on the order book that carries this
        strategy's exact tag. SQUAREOFF when the time exit was left open or the stop was already
        cancelled or rejected BEFORE this poll touched it, so a failsafe or broker square-off
        order the tracker did not place closed it (2026-11-23 APLAPOLLO and TATASTEEL were booked
        SL after the 14:55 square-off).

        `stop_status` is the stop's status read before the poll's own cancel. Never re-read it
        here: the tracker cancels a working stop itself, and that cancel proves nothing about who
        closed the position. A close nothing identifies stays "SL", the label this path always
        used (residual risk: a manual close, the 15:15 sandbox square-off or a catch-up
        settlement with a working stop). Label only: no order, price or P&L changes here.
        """
        # Classification change (BUG-041), labels only. Old: a held exit the sweep booked was
        # labelled SL, so it counted as a win or a loss. New: it is labelled TIME or SQUAREOFF
        # (as when the poll books first), which the day counters treat as not decided. P&L,
        # orders and position state are unchanged.
        if sl_filled and pos.sweep_booked_exit:
            # The sweep booked a held exit by writing its id as the stop's (BUG-041): the
            # "filled stop" is the exit order, and the stop was cancelled before it was sent.
            # A dedicated marker, not id equality: the poll's own adoption can name a filled
            # stop as the exit, and equal-looking ids must still label that SL.
            sl_filled = False
            stop_status = "cancelled"
        if sl_filled:
            return "SL"
        own = self._square_off_orders.get(key)
        if own:
            if (await fetch_order_status(own, pos.strategy)).lower() == "complete":
                return "TIME"
        elif pos.time_exit_left_open and await self._late_time_exit_filled(key, pos):
            return "TIME"
        if pos.time_exit_left_open or stop_status in ("cancelled", "canceled", "rejected"):
            return "SQUAREOFF"
        return "SL"

    async def _late_time_exit_filled(self, key: str, pos) -> bool:
        """True when the order book shows this strategy's own time-exit close complete.

        For a time exit whose result was unconfirmed, so _square_off_orders holds no id. The
        evidence is the one the time-exit booker uses (find_recent_complete_order_id: symbol,
        closing action, quantity, placed since the pass began) AND an order tag equal to this
        strategy (exact after strip, case-sensitive). An untagged order, as the failsafe
        closepositions are, never matches. Never raises: no evidence leaves the label alone.
        """
        started = self._time_exit_started
        if started is None:
            return False
        try:
            book = await fetch_orderbook() or []
        except Exception:
            logger.exception(f"{key}: order book unreadable while labelling a close")
            return False
        own = [
            o for o in book
            if isinstance(o, dict) and str(o.get("strategy") or "").strip() == pos.strategy
        ]
        action = "SELL" if pos.direction == Direction.LONG else "BUY"
        taken = frozenset(self._square_off_orders.values())
        return bool(find_recent_complete_order_id(own, pos.symbol, action, pos.quantity, started, taken))

    async def _record_closed_trade(
        self, key: str, pos, age: timedelta, pnl_delta: float, _settings
    ) -> None:
        """Book a close the broker performed (SL-M fill, or an out-of-band settlement) via the
        shared close path.

        Cancel any resting SL first. A normal SL-HIT close cancels the very order that just
        filled, which the broker safely no-ops. But an out-of-band close - e.g. OpenAlgo's own
        catch_up processor force-settling a stale MIS position - leaves the engine's SL-M order
        still resting live with nothing left to protect; nothing else in this path ever cancels
        it. Confirmed 2026-09-22: SBIN's SL-M order 26092255072374 sat live on the broker for
        ~4 hours after the engine's own close was booked here, until OpenAlgo's unrelated EOD
        squareoff finally cancelled it - and that delayed cancel's margin release then errored
        ("Refusing to release ... only 0.00 is reserved"), because the margin had already been
        freed by the earlier out-of-band settlement.
        """
        sl_filled = False
        stop_status = ""
        if pos.sl_order_id:
            # A normal SL-HIT close means the stop itself just filled. OpenAlgo refuses to
            # cancel a completed order and logs an error each time, so skip the call then.
            # Kept as read BEFORE the cancel below: the label must not see our own cancel.
            stop_status = (await fetch_order_status(pos.sl_order_id, pos.strategy)).lower()
            sl_filled = stop_status == "complete"
        if pos.sl_order_id and not sl_filled:
            try:
                cancelled = await cancel_order(pos.sl_order_id, pos.strategy)
            except Exception as e:  # noqa: BLE001 - a cancel failure must not block booking the close
                logger.error(
                    f"check_positions: cancel_order raised for SL {pos.sl_order_id} on {key}: {e}"
                )
                cancelled = False
            if cancelled:
                logger.info(f"check_positions: cancelled resting SL {pos.sl_order_id} for {key}")
            else:
                logger.debug(
                    f"check_positions: SL {pos.sl_order_id} for {key} was not cancellable "
                    "(already filled/closed, or already gone)"
                )
        await self._cancel_untracked_stops(key, pos)
        # The label is discarded when another path claimed the exit or already labelled it with
        # something other than a target leg, so read the evidence only when it will be used.
        labels = pos.exit_types or []
        label_used = not pos.claimed_exit and (not labels or labels[-1].upper().startswith("TP"))
        closer = await self._closing_label(key, pos, sl_filled, stop_status) if label_used else "SL"
        # Implied exit fill price from the PnL delta — the broker does not report one.
        base_price = pos.fill_price if pos.fill_price > 0 else pos.entry_price
        if pos.quantity > 0:
            exit_price = (
                base_price + (pnl_delta / pos.quantity)
                if pos.direction == Direction.LONG
                else base_price - (pnl_delta / pos.quantity)
            )
        else:
            exit_price = None

        record = await self.book_close(
            pos,
            pnl_delta=pnl_delta,
            exit_price=exit_price,
            exit_types=_poll_close_exit_types(pos.exit_types, pos.claimed_exit, closer),
            hold_minutes=int(age.total_seconds() / 60),
            max_trades=_settings.max_trades_per_day,
        )

        exit_str = f"{exit_price:.2f}" if exit_price is not None else "N/A"
        logger.info(
            f"Position closed: {key}, entry={base_price:.2f}, exit={exit_str}, "
            f"pnl_delta={pnl_delta:,.2f} total_pnl={record.total_pnl:,.2f} r={record.r_multiple}"
        )

    async def _maybe_send_day_summary(self, closed_keys: list) -> None:
        """Send day summary only if this poll cycle closed something.

        Ghost-closes mid-morning can empty _positions prematurely; the time-of-day
        gate that prevents a premature summary lives in maybe_send_day_summary(),
        shared with the signal-driven close paths in main.py.
        """
        if not closed_keys:
            return
        await self.maybe_send_day_summary()

    async def _check_no_progress(self, book_data: dict) -> None:
        """Move SL to entry fill price (or market-exit) for positions that haven't progressed toward TP1.

        Runs on every poll cycle after check_positions closes any SL-triggered positions.
        Only acts once per position (be_stop_applied flag prevents re-triggering).

        Two gates run independently:
          - Early gate (optional): fires at early_check_after_minutes if progress < early_min_progress_pct.
            Catches catastrophic stalls and frees the slot earlier.
          - Main gate: fires at check_after_minutes if progress < min_progress_pct.
            The historically tuned threshold (90min / 20%).
        Whichever gate's age threshold has been crossed AND its progress threshold is breached fires first.

        progress = (ltp - base_entry) / (tp - base_entry)   # LONG
                 = (base_entry - ltp) / (base_entry - tp)   # SHORT
        Where base_entry = fill_price (when use_fill_price=true and available) else signal entry_price.
        """
        from signal_engine.common.config import settings as _settings

        now = datetime.now(IST)
        gates = self._no_progress_gates(_settings)

        for pos in list(self._positions.values()):
            if pos.be_stop_applied:
                continue
            if _ladder_owns_exits(_settings, pos.strategy):
                continue
            # The loop snapshot can outlive the position: a signal exit may own it, or may
            # already have booked and removed it, since an earlier iteration awaited.
            if pos.exit_pending or self._positions.get(self._key(pos.symbol, pos.strategy)) is not pos:
                continue
            if pos.time_exit_left_open:
                continue
            if pos.fill_price == 0.0 and not pos.ever_seen_nonzero_qty:
                continue  # BUG-084: fill not established; a qty-0 row proves nothing, never act on it
            if not pos.product:
                log_unknown_product_once(pos, "no-progress check")
                continue
            if route_refusal(pos.exchange, pos.product) is None and not no_progress_applies(
                _settings, pos.strategy, pos.product
            ):
                continue  # CNC is off unless its profile opts in; anything else never acts

            fired = self._evaluate_no_progress(pos, now, gates, book_data, _settings)
            if fired is None:
                continue

            with logger.contextualize(symbol=pos.symbol):
                await self._apply_no_progress_action(pos, now, fired, _settings)

    def _no_progress_gates(self, _settings) -> "list[tuple]":
        """Build the ordered gate list: (age_threshold, progress_threshold, label).

        Chop tightener: if today already hit `trigger_count` no-progress firings, the
        early gate's age threshold is shortened. Main gate is intentionally untouched
        to preserve slow-developing winners.
        """
        chop_active = (
            _settings.no_progress_chop_tightener_enabled
            and self._day_no_progress_exits >= _settings.no_progress_chop_tightener_trigger_count
        )
        early_minutes = (
            _settings.no_progress_chop_tightener_early_check_after_minutes
            if chop_active
            else _settings.no_progress_early_check_after_minutes
        )
        if chop_active and not self._chop_tightener_logged:
            logger.info(
                f"Chop tightener engaged: {self._day_no_progress_exits} no-progress exits today "
                f">= {_settings.no_progress_chop_tightener_trigger_count} trigger; "
                f"early gate {_settings.no_progress_early_check_after_minutes}min -> {early_minutes}min"
            )
            self._chop_tightener_logged = True

        gates: list[tuple] = []
        if _settings.no_progress_loss_cut_enabled:
            gates.append(
                (
                    timedelta(minutes=_settings.no_progress_loss_cut_min_age_minutes),
                    _settings.no_progress_loss_cut_progress_threshold,  # negative threshold
                    "loss-cut",
                )
            )
        if _settings.no_progress_early_check_enabled:
            gates.append(
                (
                    timedelta(minutes=early_minutes),
                    _settings.no_progress_early_min_progress_pct,
                    "early",
                )
            )
        gates.append(
            (
                timedelta(minutes=_settings.no_progress_check_after_minutes),
                _settings.no_progress_min_progress_pct,
                "main",
            )
        )
        return gates

    def _evaluate_no_progress(self, pos, now, gates, book_data: dict, _settings):
        """Return firing details for a stalled position, or None if no gate fires.

        Returns (age, ltp, progress, progress_base, fired_threshold, fired_label).
        """
        age = now - pos.entry_time
        # A profile may drop the MAIN gate for its own strategy (no_progress_main_gate_enabled:
        # false); the loss-cut gate and every other strategy keep the list as built.
        if not no_progress_main_gate_applies(_settings, pos.strategy):
            gates = [g for g in gates if g[2] != "main"]
        # Skip if age hasn't crossed even the earliest configured gate.
        if not any(age >= g[0] for g in gates):
            return None

        # Need valid TP and entry to compute progress.
        if pos.tp <= 0 or pos.entry_price <= 0:
            return None
        # Choose progress base: fill_price (accurate) or signal entry (legacy).
        if _settings.no_progress_use_fill_price and pos.fill_price > 0:
            progress_base = pos.fill_price
        else:
            progress_base = pos.entry_price
        tp_distance = abs(pos.tp - progress_base)
        if tp_distance <= 0:
            return None

        np_entry = _entry_for_position(book_data, pos)
        ltp = np_entry.ltp if np_entry else 0.0
        if ltp <= 0:
            return None
        if np_entry.stale:
            return None  # a frozen price must never open an exit; see _mark_stale_prices()

        if pos.direction == Direction.LONG:
            progress = (ltp - progress_base) / tp_distance
        else:
            progress = (progress_base - ltp) / tp_distance

        # Find the first gate whose age threshold is crossed AND whose progress
        # threshold is breached. Iteration order: early first, then main.
        for age_threshold, progress_threshold, label in gates:
            if age >= age_threshold and progress < progress_threshold:
                return age, ltp, progress, progress_base, progress_threshold, label

        return None  # No gate fired — making enough progress for current age band.

    async def _apply_no_progress_action(self, pos, now, fired, _settings) -> None:
        """Cancel the SL, then either market-exit or move the stop to break-even."""
        age, ltp, progress, progress_base, fired_threshold, fired_label = fired

        # Claim the position before the first await (the caller checked exit_pending in the same
        # synchronous run), so a signal exit cannot place a second order on it while the stop is
        # cancelled and the market exit sent. Released below unless this action closed it.
        pos.exit_pending = True
        try:
            await self._no_progress_action_claimed(pos, now, age, ltp, progress, progress_base,
                                                   fired_threshold, fired_label, _settings)
        finally:
            if self._positions.get(self._key(pos.symbol, pos.strategy)) is pos:
                pos.exit_pending = False

    async def _no_progress_action_claimed(
        self, pos, now, age, ltp, progress, progress_base, fired_threshold, fired_label, _settings
    ) -> None:
        """The body of _apply_no_progress_action, run while the position is claimed."""
        # The sender accepts only NSE+MIS and NSE+CNC. Decide before the counter moves and before
        # the stop is cancelled: this covers both the market exit and the break-even replacement.
        refusal = route_refusal(pos.exchange, pos.product)
        if refusal is not None:
            logger.critical(
                f"No-progress action not attempted for {pos.symbol} [{pos.strategy}] "
                f"exchange={pos.exchange!r} product={pos.product!r}: {refusal}; the stop was "
                "left in place; close it by hand"
            )
            pos.be_stop_applied = True  # do not repeat on every poll
            return
        base_entry = _break_even_base(pos)
        be_price = _profit_lock_price(pos, ltp, base_entry, _settings.no_progress_profit_lock_ratio)
        use_market_exit = self._should_market_exit(now, age, progress, _settings)

        action_label = (
            "market-exit"
            if use_market_exit
            else ("profit-lock" if be_price != base_entry else "break-even")
        )
        logger.info(
            f"No-progress [{pos.symbol}] gate={fired_label}: age={age.total_seconds() / 60:.0f}min "
            f"ltp={ltp:.2f} entry={progress_base:.2f} tp={pos.tp:.2f} "
            f"progress={progress:.1%} < {fired_threshold:.0%} "
            f"-> {action_label}"
        )
        # Chop signal: count this firing toward the daily tightener.
        # Counted once per position via be_stop_applied dedup below.
        self._day_no_progress_exits += 1

        # Cancel existing SL order first (required before any sell on Indian brokers)
        if pos.sl_order_id:
            cancelled = await cancel_order(pos.sl_order_id, pos.strategy)
            if not cancelled:
                logger.warning(
                    f"No-progress: failed to cancel SL {pos.sl_order_id} for {pos.symbol}"
                )
                if not await self._stop_gone_after_failed_cancel(pos):
                    pos.be_stop_applied = True
                    return
            pos.sl_order_id = ""
        sweep = await self._cancel_untracked_stops(f"{pos.symbol}:{pos.strategy}", pos)

        pos.be_stop_applied = True  # prevent re-triggering regardless of path

        if use_market_exit:
            await self._no_progress_market_exit(pos, age, ltp, base_entry, progress)
        elif sweep is not None and sweep.readable and not sweep.clear:
            # A live twin still protects the position; a new stop beside it would leave two.
            logger.error(
                f"No-progress [{pos.symbol}]: a stop is still live after the sweep; "
                "break-even stop not placed"
            )
        else:
            await self._no_progress_break_even(pos, age, ltp, base_entry, be_price, progress)

    async def _stop_gone_after_failed_cancel(self, pos) -> bool:
        """True when a stop that refused its cancel is no longer working at the broker.

        A filled stop cannot be cancelled: selling again opens a naked short, and the next
        poll books the close. A stop that is still working (or unreadable) keeps protecting
        the position; an exit would be a new short at the broker and a break-even stop
        would stack beside it. Only a stop already cancelled or rejected lets the action go on.
        """
        status = (await fetch_order_status(pos.sl_order_id, pos.strategy)).lower()
        if status in ("cancelled", "cancel", "rejected"):
            return True
        if status in ("complete", "partially filled"):
            logger.warning(
                f"No-progress [{pos.symbol}]: SL {pos.sl_order_id} already {status}; "
                "no exit sent, the poll books the close"
            )
        else:
            logger.error(
                f"No-progress [{pos.symbol}]: SL {pos.sl_order_id} still working "
                f"(status={status or 'unreadable'}); no exit or new stop placed"
            )
        return False

    @staticmethod
    def _should_market_exit(now, age, progress: float, _settings) -> bool:
        """True if the position cannot reach TP before time exit at its current pace.

        Rate-based: project minutes needed to reach TP at current pace vs minutes remaining.
        """
        if not _settings.time_exit_enabled:
            return False
        time_exit_today = now.replace(
            hour=_settings.time_exit_hour,
            minute=_settings.time_exit_minute,
            second=0,
            microsecond=0,
        )
        minutes_to_exit = max(0, (time_exit_today - now).total_seconds() / 60)
        age_min = age.total_seconds() / 60
        rate_per_min = progress / age_min if age_min > 0 else 0.0
        if rate_per_min <= 0:
            return True  # zero rate — never reaching TP
        minutes_needed = (1.0 - progress) / rate_per_min
        return minutes_needed > minutes_to_exit

    async def _no_progress_market_exit(self, pos, age, ltp, base_entry, progress) -> None:
        """Close a stalled position at market, booking the close from its own confirmed fill.

        Tag the position before sending anything: _record_closed_trade()'s deferred fallback
        below defaults an untagged close to ["SL"], and every no-progress market exit is not
        an SL hit (confirmed 2026-09-22: SBIN and three others that day were all reported as
        SL when none were).
        """
        pos.exit_types.append("NO-PROGRESS")
        exit_order = build_exit_order(
            symbol=pos.symbol,
            exchange=pos.exchange,
            quantity=pos.quantity,
            product=pos.product,
            strategy_tag=pos.strategy,
            direction=pos.direction,
        )
        # The same sender as a signal exit: a timed-out order is reconciled against the order book
        # (adopted if it filled, resent only when the book is proven clean, otherwise held as
        # uncertain so _retry_missing_sl adds no stop beside an exit that may still land).
        # Imported here: main imports tracker, not the reverse.
        from signal_engine.engine.main import _send_exit_with_retries

        result = await _send_exit_with_retries(exit_order, pos)
        if result.settled:
            return  # the earlier exit filled and another path records the close
        if result.status == OrderStatus.TIMEOUT:
            logger.critical(
                f"No-progress market exit for {pos.symbol} is unconfirmed ({result.message}); "
                "held until the order book settles it, no stop placed meanwhile"
            )
            return
        if result.status != OrderStatus.SUCCESS:
            logger.error(f"No-progress market exit failed for {pos.symbol}: {result.message}")
            self._drop_no_progress_label(pos)
            restored = await self._restore_stop_after_failed_exit(pos)
            logger.error(
                f"SL FAILED | {pos.symbol} [{pos.strategy}]: No-progress market exit failed after "
                f"{age.total_seconds() / 60:.0f}min: {result.message}. "
                + ("Stop restored." if restored else "Stop NOT restored - position unprotected.")
            )
            return

        logger.info(f"No-progress market exit placed for {pos.symbol}: id={result.order_id}")
        # Accepted is not filled. Without the order's own price, its status says whether the exit
        # happened: a rejected or cancelled order leaves the position open with no stop, so the
        # stop goes back and the dead exit id is never filed as the closing order.
        fill_price = await fetch_order_fill_price(result.order_id, pos.strategy)
        if fill_price is None:
            status = (await fetch_order_status(result.order_id, pos.strategy)).lower()
            if status in ("rejected", "cancelled", "cancel"):
                word = "cancelled" if status == "cancel" else status
                logger.error(
                    f"No-progress market exit {result.order_id} for {pos.symbol} was accepted but "
                    f"then {word} by the broker: restoring the stop"
                )
                self._drop_no_progress_label(pos)
                pos.sl_order_id = ""
                restored = await self._restore_stop_after_failed_exit(pos)
                logger.error(
                    f"SL FAILED | {pos.symbol} [{pos.strategy}]: No-progress market exit was "
                    f"{word} by the broker after {age.total_seconds() / 60:.0f}min. "
                    + ("Stop restored." if restored else "Stop NOT restored - position unprotected.")
                )
                return
        # book_close() reads sl_order_id as "the order that will close this position" -
        # the SL was just cancelled above, so this is the only closing order id we have.
        pos.sl_order_id = result.order_id
        logger.info(
            f"No-progress exit | {pos.symbol} [{pos.strategy}] ltp={ltp:.2f} entry={base_entry:.2f} "
            f"progress={progress:.0%} age={int(age.total_seconds() / 60)}min"
        )

        # Book the close now, from this order's own confirmed fill - do not leave it for the
        # next check_positions() poll to discover qty=0 and derive P&L from the broker's
        # realised-P&L delta instead. Confirmed 2026-09-22: INFY's no-progress exit filled at
        # 1024.40 (a real -104.00 loss on entry 1021.80x40) but the deferred delta path booked
        # +281.00 instead, off a phantom implied exit price (1014.775) that was never traded -
        # the broker-delta is a portfolio-level snapshot that can be stale or shared with
        # another close in the same poll cycle, neither of which applies to an order this
        # function itself just placed and can confirm directly.
        if fill_price is None:
            logger.warning(
                f"No-progress exit for {pos.symbol}: could not confirm fill price for order "
                f"{result.order_id} - falling back to the next poll's broker-delta close"
            )
            return

        base_price = pos.fill_price if pos.fill_price > 0 else pos.entry_price
        pnl_delta = (
            (fill_price - base_price)
            if pos.direction == Direction.LONG
            else (base_price - fill_price)
        ) * pos.quantity

        async with self._pnl_lock:
            if self._positions.get(self._key(pos.symbol, pos.strategy)) is not pos:
                return  # a concurrent path already closed and unregistered this position
            _, current_realised = await self._advance_realised_baseline()

        from signal_engine.common.config import settings as _settings

        self._risk_engine.record_close(pnl_delta, strategy=pos.strategy, symbol=pos.symbol)
        try:
            await self.book_close(
                pos,
                pnl_delta=pnl_delta,
                exit_price=fill_price,
                exit_types=pos.exit_types[:],
                hold_minutes=int(age.total_seconds() / 60),
                max_trades=_settings.max_trades_per_day,
                new_realised_pnl=current_realised,
            )
        except Exception:
            # The close is already counted (record_close above). Leaving the position registered
            # would let the next poll count it again.
            logger.exception(
                f"{pos.symbol} [{pos.strategy}]: no-progress close counted but the trade record "
                "could not be saved"
            )
            self._log_poll_alert(
                "close_record_failed",
                f"{pos.symbol} [{pos.strategy}] closed and its result was counted, but the "
                "trade record could not be fully saved. Check today's trades for this position.",
            )
        self.unregister(pos.symbol, pos.strategy)
        await self.maybe_send_day_summary()

    @staticmethod
    def _drop_no_progress_label(pos) -> None:
        """Remove the NO-PROGRESS label a failed no-progress exit appended before it was sent."""
        if "NO-PROGRESS" in pos.exit_types:
            for i in range(len(pos.exit_types) - 1, -1, -1):
                if pos.exit_types[i] == "NO-PROGRESS":
                    del pos.exit_types[i]
                    break

    async def _restore_stop_after_failed_exit(self, pos) -> bool:
        """Put back the stop cancelled for a market exit the broker definitely did not take.

        The exit was rejected, or a clean order book showed no copy of it, so the position is
        still open with no protection. The stop goes back at the level it had (pos.sl).
        """
        sl_result = await place_sl_order(
            symbol=pos.symbol,
            exchange=pos.exchange,
            direction=pos.direction,
            quantity=pos.quantity,
            sl_price=pos.sl,
            product=pos.product,
            strategy_tag=pos.strategy,
            owner=getattr(pos, "entry_order_id", ""),
            reconcile=True,  # BUG-059 quantity guard (sandbox only)
        )
        if sl_result.status != OrderStatus.SUCCESS:
            logger.critical(
                f"No-progress [{pos.symbol}]: exit failed and the stop could not be restored "
                f"({sl_result.message}); the position is unprotected"
            )
            return False
        pos.sl_order_id = sl_result.order_id
        self._track_kept_level(pos, sl_result.order_id)
        logger.warning(f"No-progress [{pos.symbol}]: exit failed, stop restored at {pos.sl:.2f}")
        return True

    async def _no_progress_break_even(self, pos, age, ltp, base_entry, be_price, progress) -> None:
        """Move the stop to break-even (or the profit-lock price) on a stalled position."""
        # Not given the BUG-059 rules (reconcile, ambiguous-outcome level): an unknown outcome here
        # leaves pos.sl at the old level, the same defect on another path. Tracked as BUG-061.
        sl_result = await place_sl_order(
            symbol=pos.symbol,
            exchange=pos.exchange,
            direction=pos.direction,
            quantity=pos.quantity,
            sl_price=be_price,
            product=pos.product,
            strategy_tag=pos.strategy,
            owner=getattr(pos, "entry_order_id", ""),
        )
        if sl_result.status == OrderStatus.SUCCESS:
            pos.sl = be_price
            pos.sl_order_id = sl_result.order_id
            logger.info(
                f"Break-even SL placed for {pos.symbol}: {be_price:.2f} id={sl_result.order_id}"
            )
        else:
            logger.error(
                f"No-progress: break-even SL failed for {pos.symbol} [{pos.strategy}] after "
                f"{age.total_seconds() / 60:.0f}min: {sl_result.message}"
            )

    async def time_exit_all(
        self, only: set[str] | None = None, exclude: set[str] | None = None, final: bool = True
    ) -> None:
        """Force-close MIS positions and cancel their pending bracket orders.

        Called by the TimeExitScheduler at the configured time (e.g., 15:00 IST).
        Only NSE+MIS positions are closed (executor.is_mis_eod_leg). Every other leg is kept: no
        close is sent for it and none of its orders is cancelled. An NSE+CNC leg is a normal keep
        (it may stay open overnight); a leg the sender would refuse (BSE, NRML, malformed) is
        also kept, with a CRITICAL log, because nothing could close it.
        Uses strategy-level close/cancel APIs for reliability.

        `only` / `exclude` scope the pass to one EOD-time group (strategies with that time, or all
        strategies except those with their own time). `final` is False for every group but the
        last: the day summary and the counter reset then run once, after the final group.
        """
        from signal_engine.common.config import settings as _settings

        def _in_scope(p) -> bool:
            return (only is None or p.strategy in only) and (not exclude or p.strategy not in exclude)

        scoped = {k: v for k, v in self._positions.items() if _in_scope(v)}
        # Split MIS end-of-day legs from kept legs (one predicate, is_mis_eod_leg, used here, in
        # _close_strategy and in _working_orders).
        mis_positions = {k: v for k, v in scoped.items() if is_mis_eod_leg(v.exchange, v.product)}

        for key, kept in scoped.items():
            if key in mis_positions:
                continue
            if route_refusal(kept.exchange, kept.product) is None:
                logger.info(
                    f"Time exit: keeping {key} open, not an MIS leg: strategy={kept.strategy} "
                    f"symbol={kept.symbol} product={kept.product!r}; its stop and orders are not "
                    "cancelled and no close is sent"
                )
            elif not kept.product:
                logger.critical(
                    f"Time exit: keeping {key} open, product unknown (not confirmed MIS): "
                    f"strategy={kept.strategy} symbol={kept.symbol} exchange={kept.exchange!r} "
                    f"product={kept.product!r}; its stop is not cancelled and no close is sent; "
                    "close it by hand"
                )
            else:
                logger.critical(
                    f"Time exit: keeping {key} open, the order sender would refuse it: "
                    f"strategy={kept.strategy} symbol={kept.symbol} exchange={kept.exchange!r} "
                    f"product={kept.product!r}; its stop is not cancelled and no close is sent; "
                    "close it by hand"
                )

        eligible, unresolved = self._eod_split(mis_positions)
        self._eod_day = getattr(self, "_eod_day", {})
        self._eod_time = getattr(self, "_eod_time", "")
        self._eod_attempt_keys = set()
        self._eod_nothing_to_exit = set()
        catch_up = getattr(self, "_eod_catch_up", False)
        self._eod_catch_up = False  # one pass only
        self._eod_prior = {}
        self._eod_blocked = {}
        self._eod_outcomes = {}
        group_strategies = sorted({p.strategy for p in scoped.values()})

        if not eligible:
            logger.info("Time exit: no MIS positions to close")
            self._eod_group_summary(group_strategies, eligible, unresolved, {})
            if final:
                self._eod_day_summary()
                await self.send_day_summary()
                self._reset_day_counters()
            return
        mis_positions = eligible

        # Whole seconds: broker order timestamps carry no sub-second part, so keeping one here
        # would make an order stamped in the same second look older than the square-off.
        started = _now_ist().replace(microsecond=0)
        self._time_exit_started = started
        # Held from the first cancel to the last booking, so neither the poll nor a TP/EXIT
        # signal can book or act on a position the square-off is closing.
        self._time_exit_active = True
        self._square_off_orders = {}
        mono = _monotonic()
        now = _now_ist()
        hard_wall = now.replace(
            hour=_TIME_EXIT_HARD_DEADLINE_IST[0], minute=_TIME_EXIT_HARD_DEADLINE_IST[1],
            second=_TIME_EXIT_HARD_DEADLINE_IST[2], microsecond=0,
        )
        # deadline = min(start + soft budget, today 14:54:30 IST), on the monotonic clock. A
        # catch-up pass that starts at or after 14:54:30 has no time at all.
        self._time_exit_hard_deadline = mono + (hard_wall - now).total_seconds()
        self._time_exit_deadline = min(mono + _TIME_EXIT_BUDGET_S, self._time_exit_hard_deadline)
        self._cancel_sent = {}
        self._cancel_accepted = {}
        self._deadline_unclosed = set()
        self._skip_alerted = set()
        stops_left: int | str = "unavailable"
        try:
            # Own stop only, zero-fill gate, one exit attempt per leg; then ONE final position read.
            if catch_up:
                await self._eod_catch_up_scan(mis_positions)
            await self._square_off_strategies(mis_positions)
            still_open = await self._verify_positions_closed(mis_positions, set())
            stops_left = await self._eod_working_stops(mis_positions)
            closed = dict(mis_positions)
            if closed and self._past_hard_deadline():
                # The reads below would begin after the deadline. The closes stay tracked and the
                # poll books them from the position book.
                logger.warning("Time exit: hard deadline reached, booking left to the position poll")
            elif closed:
                await self._book_time_exit_trades(closed, _settings, started, still_open)
        finally:
            self._time_exit_active = False
            self._time_exit_deadline = None
            self._time_exit_hard_deadline = None
            self._cancel_sent = {}
            self._cancel_accepted = {}
        self._eod_group_summary(group_strategies, eligible, unresolved, {"stops": stops_left})

        # Send day summary after MIS positions are closed (deduped — may have already fired)
        if final:
            self._eod_day_summary()
            await self.send_day_summary()
            self._reset_day_counters()

    # ----- EOD pass (frozen design, decisions log sections 11-12) -------------------------------

    def _eod_split(self, mis_positions: dict) -> tuple[dict, dict]:
        """(eligible legs, unresolved legs). Unresolved exposure is never closed, only reported:
        a leg whose (symbol, exchange) is in the unresolved registry (startup / manual / kept
        unknown-fill entries) or that sits under a held late entry."""
        holds = order_reconcile.entry_holds()
        eligible: dict = {}
        unresolved: dict = {}
        held = 0
        for key, pos in mis_positions.items():
            ident = unresolved_identity_key(pos.symbol, pos.exchange)
            reason = ""
            if ident in UNRESOLVED_BROKER_IDENTITIES and not self._registry_only_other_holds(
                ident, pos, holds
            ):
                reason = "the (exchange, symbol) is in the unresolved broker-identity registry"
            elif any(
                h.symbol.upper() == pos.symbol.upper() and h.strategy == pos.strategy
                for h in holds
            ):
                reason = "a late entry hold is unresolved on this symbol"
                held += 1
            if reason:
                unresolved[key] = pos
                logger.critical(
                    f"EOD unresolved exposure: strategy={pos.strategy} symbol={pos.symbol} "
                    f"quantity={pos.quantity}: {reason}; NOT closed, no order cancelled or sent; "
                    "reconcile by hand"
                )
            else:
                eligible[key] = pos
        self._eod_held = held
        return eligible, unresolved

    @staticmethod
    def _registry_only_other_holds(ident: tuple, pos, holds: list) -> bool:
        """True when `ident` is in the unresolved registry ONLY because another strategy holds an
        ENTRY on it. An ENTRY HOLD adds its (symbol, exchange) to the registry, so a hold on
        strategy X would otherwise stop strategy Y's own tracked leg from the time exit. Such a
        leg may close: _own_close_qty sends at most its tracked quantity, never above the
        broker net in its direction, so X's possible untracked fill is never sold. Any startup
        or manual flag on the identity (a fill of unknown size) still blocks every strategy, and
        so does a hold of the leg's own strategy (checked by the caller).
        """
        if ident in UNRESOLVED_STARTUP_KEYS or ident in UNRESOLVED_MANUAL_KEYS:
            return False
        on_ident = [h for h in holds if unresolved_identity_key(h.symbol, h.exchange) == ident]
        return bool(on_ident) and all(h.strategy != pos.strategy for h in on_ident)

    def _eod_block(self, key: str, pos, outcome: str, evidence: str) -> None:
        """A leg for which no exit is sent: still open or unverifiable, CRITICAL with the evidence."""
        self._eod_blocked[key] = (outcome, evidence)
        logger.critical(
            f"EOD {outcome}: strategy={pos.strategy} symbol={pos.symbol} quantity={pos.quantity}: "
            f"no exit sent; {evidence}"
        )

    async def _eod_gate_stop(self, key: str, pos) -> bool:
        """Cancel the leg's OWN stop id, read its state once; True only for a CANCELLED stop with
        zero filled quantity (the one case that permits the MARKET exit)."""
        strategy, sl_id = pos.strategy, pos.sl_order_id
        self._cancel_sent.setdefault(strategy, {})[sl_id] = {"orderid": sl_id}
        try:
            if await cancel_order(sl_id, strategy):
                self._cancel_accepted.setdefault(strategy, {})[sl_id] = {"orderid": sl_id}
        except Exception:
            logger.exception(f"Time exit: cancel_order raised for stop {sl_id}")
        detail = await fetch_order_detail(sl_id, strategy) if self._can_begin(_API_CALL_WORST_S, strategy) else None
        if detail is None:
            self._eod_block(key, pos, "unverifiable", f"stop {sl_id} state unreadable after the cancel")
            return False
        status = str(detail.get("order_status") or detail.get("orderstatus") or "").strip().lower()
        filled = order_reconcile.read_filled_quantity(detail)
        if status in ("cancelled", "canceled", "cancel", "rejected", "expired"):
            if filled is None:  # a missing key is unreadable, never zero
                self._eod_block(key, pos, "unverifiable", f"stop {sl_id} {status} but filled quantity unreadable")
                return False
            if filled:
                self._eod_block(key, pos, "still open", f"stop {sl_id} {status} with filled quantity {filled}")
                return False
            return True
        if not status:
            self._eod_block(key, pos, "unverifiable", f"stop {sl_id} status unreadable")
            return False
        if status in ("complete", "completed", "filled"):
            self._eod_block(key, pos, "still open", f"stop {sl_id} is {status} (filled quantity {filled})")
        elif "partial" in status or filled:
            self._eod_block(key, pos, "still open", f"stop {sl_id} partly filled (status {status}, filled {filled})")
        else:
            self._eod_block(key, pos, "still open", f"stop {sl_id} not cancelled: status {status}")
        return False

    async def _eod_catch_up_scan(self, legs: dict) -> None:
        """Restart catch-up only: the in-memory record of an earlier pass is gone, so look for
        this leg's earlier exit attempt in the broker order book (today's orders only): a MARKET
        order on the exit side for the same symbol and strategy, in any state. Such a leg is
        reported "still open", no exit (the frozen design allows no retry). An unreadable book
        cannot rule an earlier attempt out, so every leg is "unverifiable", no exit. One read."""
        book = await fetch_orderbook() if self._can_begin(_ORDERBOOK_READ_WORST_S, hard_only=True) else None
        for key, pos in legs.items():
            if not isinstance(book, list):
                self._eod_prior[key] = (
                    "unverifiable",
                    "restart catch-up: the order book was unreadable, an earlier exit attempt today "
                    "cannot be ruled out; no retry (frozen design)",
                )
                continue
            action = "SELL" if pos.direction == Direction.LONG else "BUY"
            for o in book:
                if not isinstance(o, dict):
                    continue
                if (
                    str(o.get("symbol") or "").upper() == pos.symbol.upper()
                    and str(o.get("strategy") or pos.strategy) == pos.strategy
                    and str(o.get("action") or "").upper() == action
                    and str(o.get("pricetype") or "").upper() == "MARKET"
                ):
                    oid = str(o.get("orderid") or o.get("order_id") or "?")
                    st = str(o.get("order_status") or o.get("status") or "?")
                    self._eod_prior[key] = (
                        "still open",
                        f"exit already attempted earlier today (order {oid}, status {st}); "
                        "no retry (frozen design)",
                    )
                    break

    async def _square_off_strategies(self, mis_positions: dict) -> tuple[set[str], set[str]]:
        """Per eligible leg: cancel its own stop, gate on a cancelled zero-fill stop, send ONE
        MARKET exit. No order-book cancel-all, no retry, no replacement, no stop restore.

        Returns (set(), set()) for compatibility; per-leg results are in _eod_attempt_keys and
        _eod_blocked and are classified by _verify_positions_closed.
        """
        for key, pos in sorted(mis_positions.items()):
            strategy = pos.strategy
            if key in self._eod_prior:
                outcome, evidence = self._eod_prior[key]
                self._eod_block(key, pos, outcome, evidence)
                continue
            if not self._can_begin(_CANCEL_CALL_WORST_S + _API_CALL_WORST_S + _CLOSE_BEGIN_MIN_S, strategy):
                self._eod_block(key, pos, "still open", "no time left before the deadline")
                continue
            if pos.sl_order_id and not await self._eod_gate_stop(key, pos):
                continue
            logger.info(f"Time exit: closing {key} (one MARKET exit, no retry)")
            self._eod_in_pass = True
            try:
                await self._close_strategy(strategy, {pos.symbol}, only_key=key)
            finally:
                self._eod_in_pass = False
            if key not in self._eod_attempt_keys and key not in self._eod_nothing_to_exit:
                self._eod_block(key, pos, "still open", "the exit could not be sent")
        return set(), set()

    async def _verify_positions_closed(self, mis_positions: dict, skipped: set[str]) -> set:
        """ONE positionbook read for the group, then classify every leg. No retry, no re-send.

        Outcomes: closed (flat/absent row after a successful read), partially closed (remaining
        smaller than before), still open (unchanged, no exit sent, or reversed), unverifiable
        (read failed/malformed, row unreadable, or the stop state was unreadable). A shared row
        (another tracked leg on the same symbol and product) is never read as closed unless flat.
        Returns the keys that are not closed.
        """
        book = await fetch_positionbook() if self._can_begin(_API_CALL_WORST_S, hard_only=True) else None
        outcomes: dict = {}
        hold_book: list = []
        hold_book_read = False
        if not isinstance(book, list) or any(not isinstance(r, dict) for r in book):
            for key, pos in mis_positions.items():
                outcomes[key] = ("unverifiable", "positionbook unreadable or malformed")
                logger.critical(
                    f"EOD unverifiable: strategy={pos.strategy} symbol={pos.symbol} quantity={pos.quantity}: "
                    "final positionbook read failed or was malformed; not treated as flat"
                )
            self._eod_outcomes = outcomes
            return set(mis_positions)
        for key, pos in mis_positions.items():
            ident = (pos.exchange, pos.symbol.upper(), pos.product)
            rows = [
                r for r in book
                if isinstance(r, dict)
                and (str(r.get("exchange") or ""), str(r.get("symbol") or "").upper(), str(r.get("product") or "")) == ident
            ]
            qty: int | None = 0
            if len(rows) > 1:
                qty = None
            elif rows:
                try:
                    raw = rows[0].get("quantity")
                    qty = None if raw is None or isinstance(raw, bool) else int(float(str(raw).strip()))
                except (TypeError, ValueError):
                    qty = None
            shared = any(
                k != key and (p.exchange, p.symbol.upper(), p.product) == ident for k, p in self._positions.items()
            )
            # Another strategy's ENTRY HOLD on the symbol: its fill (if any) is in this row but is
            # not tracked, so the row cannot be read as this leg's. Same treatment as a shared row.
            foreign_hold = any(
                h.symbol.upper() == pos.symbol.upper()
                and (h.exchange or "").upper() == (pos.exchange or "").upper()
                and h.strategy != pos.strategy
                for h in order_reconcile.entry_holds()
            )
            shared = shared or foreign_hold
            blocked = self._eod_blocked.get(key)
            if qty is not None and qty != 0 and foreign_hold and not blocked and key in self._square_off_orders:
                if not hold_book_read:
                    hold_book = (
                        await fetch_orderbook() if self._can_begin(_ORDERBOOK_READ_WORST_S, hard_only=True) else None
                    ) or []
                    hold_book_read = True
                if self._close_complete(key, hold_book):
                    outcomes[key] = (
                        "closed",
                        f"its own exit order is complete; broker quantity {qty} belongs to another strategy's held entry",
                    )
                    continue
            if qty is None:
                outcomes[key] = ("unverifiable", "broker row unreadable or ambiguous")
            elif qty == 0 and blocked:
                # A blocked leg is never closed because its symbol row looks flat (its own stop
                # filled or is unreadable, kept entry, ...): it keeps its block outcome.
                outcomes[key] = blocked
            elif qty == 0:
                outcomes[key] = ("closed", "broker row flat or absent")
            else:
                signed_leg = 1 if pos.direction == Direction.LONG else -1
                if qty * signed_leg < 0 and not shared:
                    outcomes[key] = ("still open", "UNEXPECTED OPPOSITE POSITION / REVERSAL")
                    logger.critical(
                        f"EOD UNEXPECTED OPPOSITE POSITION / REVERSAL: strategy={pos.strategy} "
                        f"symbol={pos.symbol} tracked={pos.direction.value} {pos.quantity}, broker net {qty}"
                    )
                elif shared:
                    outcomes[key] = ("still open", f"shared symbol: broker net {qty} not attributable; not closed")
                elif abs(qty) < pos.quantity:
                    outcomes[key] = ("partial", f"remaining {abs(qty)} of {pos.quantity}")
                elif blocked and blocked[0] == "unverifiable":
                    outcomes[key] = blocked
                else:
                    outcomes[key] = ("still open", f"broker still holds {qty}")
            if outcomes[key][0] in ("partial", "still open") and not (blocked or outcomes[key][1].startswith("UNEXPECTED")):
                logger.critical(
                    f"EOD {outcomes[key][0]}: strategy={pos.strategy} symbol={pos.symbol} "
                    f"quantity={pos.quantity}: {outcomes[key][1]}"
                )
            elif outcomes[key][0] == "unverifiable" and not blocked:
                logger.critical(
                    f"EOD unverifiable: strategy={pos.strategy} symbol={pos.symbol} "
                    f"quantity={pos.quantity}: {outcomes[key][1]}"
                )
        self._eod_outcomes = outcomes
        return {k for k, (o, _) in outcomes.items() if o != "closed"}

    async def _eod_working_stops(self, mis_positions: dict):
        """Working stop orders of the group's strategies still on the order book: an integer, or
        'unavailable' when the book cannot be read (never 0 for unknown)."""
        if not self._can_begin(_ORDERBOOK_READ_WORST_S, hard_only=True):
            return "unavailable"
        book = await fetch_orderbook()
        if not isinstance(book, list):
            return "unavailable"
        strategies = {p.strategy for p in mis_positions.values()}
        ids = {p.sl_order_id for p in mis_positions.values() if p.sl_order_id}
        count = 0
        for o in book:
            if not isinstance(o, dict):
                continue
            status = str(o.get("order_status") or o.get("status") or "").lower()
            if status not in _WORKING_ORDER_STATUSES:
                continue
            oid = str(o.get("orderid") or o.get("order_id") or "")
            kind = str(o.get("pricetype") or o.get("price_type") or "").upper()
            if oid in ids or (kind in ("SL", "SL-M") and str(o.get("strategy") or "").strip() in strategies):
                count += 1
        return count

    def _eod_group_summary(self, strategies: list, eligible: dict, unresolved: dict, extra: dict) -> None:
        """One parseable key=value INFO line per pass group; adds to the day totals."""
        from signal_engine.common.config import settings as _settings

        counts = {"closed": 0, "partial": 0, "still open": 0, "unverifiable": 0}
        for o, _ in self._eod_outcomes.values():
            counts[o] += 1
        stops = extra.get("stops", 0 if not eligible else "unavailable")
        label = self._eod_time or f"{_settings.time_exit_hour:02d}:{_settings.time_exit_minute:02d}"
        fields = {
            "eod_time": label,
            "strategies": ",".join(strategies) or "-",
            "eligible": len(eligible),
            "exit_attempts": len(self._eod_attempt_keys),
            "closed": counts["closed"],
            "partial": counts["partial"],
            "still_open": counts["still open"],
            "unverifiable": counts["unverifiable"],
            "unresolved_exposure": len(unresolved),
            "working_stops_remaining": stops,
            "account_wide_ops": 0,
        }
        logger.info("EOD GROUP SUMMARY " + " ".join(f"{k}={v}" for k, v in fields.items()))
        day = self._eod_day
        for k in ("eligible", "exit_attempts", "closed", "partial", "still_open", "unverifiable", "unresolved_exposure"):
            day[k] = day.get(k, 0) + fields[k]
        day["held"] = day.get("held", 0) + min(getattr(self, "_eod_held", 0), fields["unresolved_exposure"])
        day.setdefault("times", []).append(label)
        day.setdefault("strategies", set()).update(s for s in strategies)
        day["stops"] = "unavailable" if "unavailable" in (day.get("stops"), stops) else day.get("stops", 0) + stops

    def _eod_day_summary(self, failure: str = "", keep_failed: bool = False) -> None:
        """One day summary line after the final group; clears the EOD day totals.

        `failure` is the exception class of a pass that raised. A failure stays on the day until
        the final summary (`keep_failed` holds it for a non-final group), so a later group cannot
        report a clean day.
        """
        d = self._eod_day
        failed = failure or getattr(self, "_eod_failed", "")
        operational, exit_verdict = _eod_verdict(d, failed=bool(failed))
        logger.info(
            "EOD DAY SUMMARY "
            + f"eod_time={','.join(d.get('times', [])) or '-'} strategies={','.join(sorted(d.get('strategies', ()))) or '-'} "
            + " ".join(
                f"{k}={d.get(k, 0)}"
                for k in ("eligible", "exit_attempts", "closed", "partial", "still_open", "unverifiable", "unresolved_exposure")
            )
            + f" working_stops_remaining={d.get('stops', 0)} account_wide_ops=0"
            + f" operational={operational} exit={exit_verdict} held={d.get('held', 0)}"
            + (f" failure={failed}" if failed else "")
        )
        self._eod_day = {}
        self._eod_failed = failed if keep_failed else ""

    def _time_exit_budget_exhausted(self) -> bool:
        """True once the running time-exit pass has used its time budget."""
        return self._time_exit_deadline is not None and _monotonic() >= self._time_exit_deadline

    def _past_hard_deadline(self) -> bool:
        """True once the running pass is past 14:54:30 IST."""
        hard = self._time_exit_hard_deadline
        return hard is not None and _monotonic() >= hard

    def _touched(self, strategies) -> bool:
        """True when this pass sent a cancel for any of `strategies`."""
        names = {strategies} if isinstance(strategies, str) else set(strategies or ())
        return any(name in self._cancel_sent for name in names)

    def _work_left(self, strategies=None) -> float:
        """Seconds of confirmation and close work left before the hard deadline (infinite outside
        a pass). The final state read's reserve is kept free once a cancel was sent."""
        hard = self._time_exit_hard_deadline
        if hard is None:
            return float("inf")
        left = hard - _monotonic()
        if self._touched(strategies):
            left -= _PROTECT_RESERVE_S
        return left

    def _can_begin(
        self, cost: float, strategies=None, *, hard_only: bool = False, new_work: bool = False,
        soft_cost: float = 0.0,
    ) -> bool:
        """True when a call costing at most `cost` seconds may begin.

        Hard limit (14:54:30 IST): the worst case of the call must end before it, so no call runs
        past it. Soft limit (start + 300 s budget): a strategy this pass has not cancelled for yet,
        or a new cancel-and-close cycle, begins only while the budget is not used up (and, for
        the first cancel, only when `soft_cost` seconds remain). Once a cancel was sent for the
        strategy the soft limit no longer applies: its confirmation and close run to the hard
        deadline. `hard_only` (the final state read) ignores the soft limit and the reserve.
        Outside a pass (no deadline set) everything is allowed.
        """
        now = _monotonic()
        hard, soft = self._time_exit_hard_deadline, self._time_exit_deadline
        if hard is not None:
            left = hard - now
            if not hard_only and self._touched(strategies):
                left -= _PROTECT_RESERVE_S
            if left <= 0 or left < cost:
                return False
        if soft is not None and not hard_only and (new_work or not self._touched(strategies)):
            if soft - now <= 0 or soft - now < soft_cost:
                return False
        return True

    # unused by the EOD pass (frozen design); kept for existing tests; remove with them
    async def _cancel_strategy_orders(self, strategy: str, symbols: set[str]) -> tuple[bool, list[str]]:
        """Cancel `strategy`'s working orders by order id. Never a broker-wide cancel-all.

        Reads the order book once. An unreadable book cancels nothing and counts as incomplete,
        so the caller's retry path reads it again. Returns (all cancels accounted for, ids that
        had already filled).
        """
        complete, filled, _, _ = await self._cancel_strategy_pass(strategy, symbols)
        return complete, filled

    # unused by the EOD pass (frozen design); kept for existing tests; remove with them
    async def _cancel_strategy_pass(
        self, strategy: str, symbols: set[str]
    ) -> tuple[bool, list[str], list | None, int]:
        """One read and one by-id cancel pass: (complete, filled ids, book or None, working count)."""
        if not self._can_begin(_ORDERBOOK_READ_WORST_S, strategy):
            logger.warning(f"Time exit: no time left to read the order book for strategy={strategy}")
            return False, [], None, 0
        book = await fetch_orderbook()
        if book is None:
            logger.warning(f"Time exit: order book unreadable, nothing cancelled for strategy={strategy}")
            return False, [], None, 0
        working = self._working_orders(book, {strategy}, symbols, positions=self._positions)
        complete, filled = await self._cancel_working_by_id(working, {strategy})
        return complete, filled, book, len(working)

    # unused by the EOD pass (frozen design); kept for existing tests; remove with them
    async def _cancel_working_by_id(self, working: list[dict], strategies: set[str]) -> tuple[bool, list[str]]:
        """Cancel each working order by id and keep going whatever one cancel returns.

        An order whose cancel is refused because it is already complete (the fill won the race)
        counts as filled, not as a failure. Any other failure, and an order with no id, is logged
        and makes the result incomplete; the caller's retry re-reads the book.
        Returns (complete, ids already filled).
        """
        complete = True
        filled: list[str] = []
        for o in working:
            order_id = str(o.get("orderid") or o.get("order_id") or "")
            tag = str(o.get("strategy") or "").strip() or next(iter(sorted(strategies)))
            if not order_id:
                logger.warning(
                    f"Time exit: working order with no id skipped ({o.get('symbol')} {o.get('action')}), "
                    "cancel incomplete"
                )
                complete = False
                continue
            owner = tag if tag in strategies else next(iter(sorted(strategies)))
            # The first cancel of a strategy needs the time to confirm it and close; a later one
            # (the strategy is already in the cancel-and-close sequence) needs its own call only.
            first = owner not in self._cancel_sent
            if not self._can_begin(
                _CANCEL_START_MIN_S if first else _CANCEL_CALL_WORST_S, owner,
                soft_cost=_CANCEL_START_MIN_S if first else 0.0,
            ):
                logger.warning(
                    f"Time exit: no time left to cancel {order_id} ({owner}); nothing more is cancelled"
                )
                complete = False
                break
            self._cancel_sent.setdefault(owner, {})[order_id] = o
            try:
                cancelled = await cancel_order(order_id, tag)
            except Exception:
                logger.exception(f"Time exit: cancel_order raised for {order_id}")
                cancelled = False
            if cancelled:
                self._cancel_accepted.setdefault(owner, {})[order_id] = o
                continue
            # cancel_order reports only a bool: ask the broker whether the fill won the race
            try:
                status = str(await fetch_order_status(order_id, tag) or "").strip().lower()
            except Exception:
                logger.exception(f"Time exit: status check raised for {order_id}")
                status = ""
            if status in ("complete", "completed"):
                logger.info(f"Time exit: order {order_id} already complete, nothing to cancel")
                filled.append(order_id)
                continue
            logger.warning(f"Time exit: cancel failed for order {order_id} ({tag}), continuing")
            complete = False
        return complete, filled

    # unused by the EOD pass (frozen design); kept for existing tests; remove with them
    async def _close_after_confirmed_cancel(
        self, strategy: str, symbols: set[str], first_book: list | None = None
    ) -> bool:
        """Close the strategy's positions once no order of it is working. False = not closed.

        When the cancel cannot be confirmed, the engine cannot know what the stop will leave
        open, so it does not close (owner decision 2026-10-25): the position keeps its stop and
        a CRITICAL alert asks for a manual close before the broker square-off. `first_book` is a
        book just read that showed no working order; it stands for the first confirmation read.
        """
        cleared, detail = await self._clear_working_orders({strategy}, symbols, first_book=first_book)
        if not cleared:
            await self._skip_time_exit(strategy, symbols, detail)
            return False
        if not self._can_begin(_CLOSE_BEGIN_MIN_S, strategy):
            # The cancel is confirmed and the position is not closed: the stop must be looked at.
            await self._skip_time_exit(strategy, symbols, _BUDGET_CLOSE_DETAIL)
            return False
        logger.info(f"Time exit: closing {strategy}'s own positions ({', '.join(sorted(symbols))})")
        await self._close_strategy(strategy, symbols)
        if strategy in self._deadline_unclosed:
            await self._skip_time_exit(strategy, symbols, _BUDGET_CLOSE_DETAIL)
            return False
        return True

    # unused by the EOD pass (frozen design); kept for existing tests; remove with them
    async def _skip_time_exit(self, strategy: str, symbols: set[str], detail: str) -> None:
        """Alert, once per strategy per pass, that a strategy was not closed, and say what is true.

        When this pass sent no cancel for the strategy, nothing was changed and the alert says so
        without a read. When it did, the stop status and the net position are read now (inside the
        hard deadline) and the alert states them. A stop this pass cancelled on a position that is
        still open is put back in the pass when the time and the book allow it (see _restore_stop);
        otherwise the leg is flagged and only the 14:55 square-off acts on it. Never claims a
        stop it has not read.
        """
        if strategy in self._skip_alerted:
            return
        self._skip_alerted.add(strategy)
        names = ", ".join(sorted(symbols))
        logger.critical(
            f"Time exit SKIPPED for {strategy} ({names}): {detail}; position not closed by the time exit"
        )
        if detail == _BUDGET_CLOSE_DETAIL:
            head = f"TIME EXIT SKIPPED for {strategy} ({names}): {detail}."
        else:
            head = f"TIME EXIT SKIPPED for {strategy} ({names}): pending orders not confirmed cancelled ({detail})."
        now = _now_ist()
        if now.hour > 15 or (now.hour == 15 and now.minute >= 30):
            return  # the market is closed: nothing to act on, no alert goes out
        if not self._touched(strategy):
            body = (
                "The time exit sent no cancel and no close for this strategy, so its orders are as "
                "they were. "
            )
            if now >= now.replace(hour=14, minute=55, second=0, microsecond=0):
                body += (
                    "The 14:55 square-off has already run: check the position book for anything "
                    "still open."
                )
            else:
                body += (
                    "The 14:55 square-off closes any open position; close it by hand sooner if you "
                    "do not want to wait."
                )
        else:
            body = await self._left_open_state(strategy, symbols)
        logger.error(f"{head} {body}")

    # unused by the EOD pass (frozen design); kept for existing tests; remove with them
    async def _left_open_state(self, strategy: str, symbols: set[str]) -> str:
        """Read the strategy's stop status and own position and describe them for the trader.

        One order-book read and one net-position read per symbol, each only when it fits before
        the hard deadline. A stop this pass cancelled, on a position this strategy still holds,
        with no working stop on the book and no close order sent, is placed again here when the
        time left allows it (see _restore_stop); the text says what was actually done.
        """
        # Only the cancels the broker accepted: a cancel that lost the race to a fill removed nothing.
        sent = self._cancel_accepted.get(strategy, {})
        book = None
        if self._can_begin(_ORDERBOOK_READ_WORST_S, strategy, hard_only=True):
            book = await fetch_orderbook()
        if book is None:
            return (
                "The state of its stop and of the position could not be confirmed: the order book "
                "could not be read in time. Check the order book and the position book now."
            )
        working = self._working_orders(book, {strategy}, symbols)
        parts: list[str] = []
        for symbol in sorted(symbols):
            key, pos = next(
                (
                    (k, p) for k, p in self._positions.items()
                    if p.strategy == strategy and p.symbol == symbol
                ),
                (None, None),
            )
            if pos is None:
                continue
            own = None
            if self._can_begin(_API_CALL_WORST_S, strategy, hard_only=True):
                net = await fetch_net_position(symbol, strategy, pos.exchange or "NSE", pos.product)
                if net is not None:
                    own = net - self._others_signed_qty(key, pos, book)
            parts.append(f"{symbol}: " + await self._describe_left_open(pos, symbol, working, sent, own))
        return " ".join(parts) or "The position could not be found in the tracker."

    def _others_signed_qty(self, key: str, pos, book: list) -> int:
        """Signed quantity the OTHER tracked legs on this symbol still hold at the broker.

        As _own_close_qty counts it, without a read: a leg whose close this pass sent no longer
        holds its shares only when the `book` shows that close complete (working, absent or an
        unreadable book leave the leg counted); neither does a leg whose unconfirmed exit the
        `book` shows complete.
        """
        others = 0
        for k, p in self._positions.items():
            if (
                k == key
                or (p.symbol, p.exchange, p.product) != (pos.symbol, pos.exchange, pos.product)
            ):
                continue
            if k in self._square_off_orders and self._close_complete(k, book):
                continue
            if k not in self._square_off_orders and self._exit_uncertain(p) and self._uncertain_exit_filled(p, book):
                continue
            others += p.quantity if p.direction == Direction.LONG else -p.quantity
        return others

    def _close_complete(self, key: str, book) -> bool:
        """True only when `book` shows the close order this pass sent for `key` complete."""
        order_id = self._square_off_orders.get(key)
        for o in book or []:
            if isinstance(o, dict) and order_id and str(o.get("orderid") or o.get("order_id") or "") == order_id:
                status = str(o.get("order_status") or o.get("status") or "").strip().lower()
                return status in ("complete", "completed")
        return False

    # unused by the EOD pass (frozen design); kept for existing tests; remove with them
    async def _describe_left_open(self, pos, symbol: str, working: list, sent: dict, own) -> str:
        """One symbol's sentence. `own` is this strategy's signed broker quantity (None = unread).

        May place the cancelled stop again (see _restore_stop); every sentence states only what
        was read or done here.
        """
        stops = [
            o for o in working
            if str(o.get("symbol") or "").upper() == symbol.upper() and self._is_stop_row(o, pos)
        ]
        stop_cancelled = any(
            str(o.get("symbol") or "").upper() == symbol.upper() and self._is_stop_row(o, pos)
            for o in sent.values()
        ) or (bool(pos.sl_order_id) and pos.sl_order_id in sent)
        if own is None:
            return "its position could not be confirmed. Check the position book now."
        held = own if pos.direction == Direction.LONG else -own
        if held <= 0:
            return (
                "the position is closed, and its stop was cancelled by the time exit."
                if stop_cancelled else "the position is closed."
            )
        if stops:
            return "its stop order is still working and the position is still open. Close it by hand before the broker square-off."
        if not stop_cancelled:
            return "the position is open and has no working stop. Check the order book now."
        if self._key(pos.symbol, pos.strategy) in self._square_off_orders:
            return (
                "the position is open, its stop was cancelled and a close order was already sent. "
                "No new stop is placed beside that close. Check the position book now."
            )
        if pos.exit_pending or pos.claimed_exit:
            return "the position is open, its stop was cancelled and an exit is in progress. Check the position book now."
        if order_reconcile.get_uncertain(pos.strategy, pos.symbol) is not None:
            return (
                "the position may still be open: its stop was cancelled and its exit order was sent "
                "but not confirmed. No new stop is placed beside that order. Check the position "
                "book now; the 14:55 square-off closes anything still open."
            )
        other = [o for o in working if str(o.get("symbol") or "").upper() == symbol.upper()]
        if other:
            # Any working order of this strategy on the symbol (a LIMIT target whose cancel failed,
            # a close, a stop of another kind): a stop beside it could reverse the position.
            pos.time_exit_left_open = True  # only the 14:55 square-off acts on it
            # The cancelled stop's id stays in pos.sl_order_id, so the missing-stop retry (which
            # needs it empty) does not resume for this leg after 15:00: the square-off closes it.
            names = ", ".join(
                f"{o.get('pricetype') or o.get('price_type') or 'order'} "
                f"{o.get('orderid') or o.get('order_id') or '?'}"
                for o in other
            )
            return (
                f"the position is open ({held} shares) and its stop was cancelled by the time exit, "
                f"but an order of this strategy is still working on the order book ({names}). "
                "No new stop is placed beside it. Check the order book now; the 14:55 square-off "
                "closes the position."
            )
        return await self._restore_stop(pos, symbol, min(pos.quantity, held))

    # unused by the EOD pass (frozen design); kept for existing tests; remove with them
    async def _restore_stop(self, pos, symbol: str, qty: int) -> str:
        """Put back the stop this pass cancelled, for the strategy's OWN open quantity.

        Called only when the position is open, no stop is working, no close was sent and no exit
        runs. The poll that would normally do this is paused during the pass, so it is done here,
        with the existing place_sl_order at the stop's recorded trigger, only when the order and
        the book read that confirms it fit before the hard deadline. Never an exit order.
        """
        from signal_engine.common.config import settings as _settings

        pos.sl_order_id = ""  # the tracked id is the one this pass cancelled
        no_new_stop = "No new stop will be placed before 14:55; the 14:55 square-off closes this position."
        if not _settings.bracket_enabled:
            return (
                f"the position is open ({qty} shares) and its stop was cancelled by the time exit. "
                "Stop orders are switched off in the settings, so no new stop is placed. It will be "
                "closed by the 14:55 square-off."
            )
        hard = self._time_exit_hard_deadline
        left = None if hard is None else hard - _monotonic() - _ORDERBOOK_READ_WORST_S
        if not self._can_begin(_STOP_PLACE_MIN_S, pos.strategy, hard_only=True):
            logger.warning(f"Time exit: {symbol} [{pos.strategy}] no time left to place the stop again")
            # Flagged: the poll's missing-stop retry leaves it to the 14:55 square-off.
            pos.time_exit_left_open = True
            return (
                f"the position is open ({qty} shares) and its stop was cancelled by the time exit. "
                f"A protective stop could not be confirmed (no time was left to place one). {no_new_stop}"
            )
        logger.warning(f"Time exit: {symbol} [{pos.strategy}] stop cancelled, position open: placing the stop again")
        key = (pos.strategy.upper(), pos.symbol.upper(), "SELL" if pos.direction == Direction.LONG else "BUY")
        started = datetime.now(IST).replace(microsecond=0)  # taken before the send, as the executor does
        try:
            result = await asyncio.wait_for(
                place_sl_order(
                    symbol=pos.symbol, exchange=pos.exchange, direction=pos.direction,
                    quantity=qty, sl_price=pos.sl, product=pos.product, strategy_tag=pos.strategy,
                    owner=getattr(pos, "entry_order_id", ""),
                    reconcile=True,  # BUG-059 quantity guard (sandbox only)
                ),
                timeout=None if left is None else max(1.0, left),
            )
        except BaseException as exc:  # a cut or a cancelled task may leave the order at the broker
            self._mark_stop_unconfirmed(key, started)
            if not isinstance(exc, Exception):
                pos.time_exit_left_open = True
                raise  # CancelledError and the like propagate; the stop lock is released by the executor
            logger.exception(f"Time exit: placing the stop for {symbol} [{pos.strategy}] did not finish")
            result = None
        unconfirmed = (
            f"the position is open ({qty} shares) and its stop was cancelled by the time exit. "
            f"A protective stop could not be confirmed (the broker did not confirm one). {no_new_stop}"
        )
        if result is None or result.status != OrderStatus.SUCCESS:
            # An error or a time-out may still have left an order at the broker: the next
            # place_sl_order for this stop reads the book first and adopts it.
            self._mark_stop_unconfirmed(key, started)
            pos.time_exit_left_open = True
            return unconfirmed
        pos.sl_order_id = result.order_id
        self._track_kept_level(pos, result.order_id)
        pos.sl_retry_count = 0
        pos.last_sl_retry_at = None
        book = None
        if self._can_begin(_ORDERBOOK_READ_WORST_S, pos.strategy, hard_only=True):
            book = await fetch_orderbook()
        rows = self._working_orders(book, {pos.strategy}, {symbol}) if book is not None else []
        if not any(str(o.get("orderid") or o.get("order_id") or "") == result.order_id for o in rows):
            pos.time_exit_left_open = True
            return unconfirmed
        return (
            f"the position is open ({qty} shares) and its stop was cancelled by the time exit. A new "
            f"stop was placed and confirmed on the order book (id {result.order_id}) at the same "
            "trigger price. The 14:55 square-off cancels it and closes the position."
        )

    @staticmethod
    def _mark_stop_unconfirmed(key: tuple, started: datetime) -> None:
        """Record that a stop submission for `key` has an unknown outcome, as the executor does when
        its own send times out: the next place_sl_order for the key reads the book first, adopts a
        stop that landed and sends nothing within the resend grace."""
        _UNCONFIRMED_SL.add(key)
        _SCAN_BEFORE_CLEAR.add(key)  # the duplicate-stop resolver may not clear the flag unscanned
        _EPISODE_START.setdefault(key, started)
        _PENDING_DUPLICATE_STOPS.add(key, "")
        _LAST_UNKNOWN_SEND[key] = time.monotonic()

    @staticmethod
    def _is_stop_row(row: dict, pos) -> bool:
        """True for a stop order row: the tracked stop id, or a stop-type order."""
        oid = str(row.get("orderid") or row.get("order_id") or "")
        kind = str(row.get("pricetype") or row.get("price_type") or "").upper()
        return bool(pos.sl_order_id and oid == pos.sl_order_id) or kind in ("SL", "SL-M")

    async def _close_strategy(self, strategy: str, symbols: set[str], only_key: str | None = None) -> None:
        """Close `strategy`'s own tracked MIS legs on `symbols`, one MARKET order per leg.

        Not OpenAlgo /closeposition: that closes every open position in the account whatever
        the strategy tag. On 2026-10-28 BREAKINGTRADE's 14:45 call also closed
        BREAKINGTRADE-RI's ANGELONE leg and three EVWAP-EARLY-PY positions, none of them booked.
        """
        # Imported here: main imports tracker, not the reverse.
        from signal_engine.engine.main import _get_exit_lock, _send_exit_with_retries

        for key, pos in list(self._positions.items()):
            if pos.strategy != strategy or pos.symbol not in symbols:
                continue
            if only_key is not None and key != only_key:
                continue
            if not is_mis_eod_leg(pos.exchange, pos.product):
                # A kept leg (CNC, or one the sender would refuse). Already logged once by
                # time_exit_all when it left this leg out.
                continue
            # A signal exit may be mid-flight for this leg (it holds the leg's exit lock while it
            # cancels, sends and books). Selling beside it can sell the position twice and leave
            # a reversed one the engine does not track (E-06), so wait for it, then look again.
            lock = _get_exit_lock(pos.symbol, pos.strategy)
            # The wait never runs past the deadline: shortened to the time left.
            wait = min(_EXIT_LOCK_WAIT_SECONDS, max(0.0, self._work_left(strategy)))
            out_of_time = wait < _EXIT_LOCK_WAIT_SECONDS
            try:
                if wait <= 0:
                    raise TimeoutError
                await asyncio.wait_for(lock.acquire(), timeout=wait)
            except TimeoutError:
                if out_of_time:
                    logger.warning(f"Time exit: {key} - no time left to wait for the running exit")
                    self._deadline_unclosed.add(strategy)
                    continue
                logger.critical(
                    f"Time exit: {key} - an exit is still in progress after "
                    f"{_EXIT_LOCK_WAIT_SECONDS:.0f}s; no second order sent. Check the position book "
                    "before the broker square-off."
                )
                continue
            try:
                if self._positions.get(key) is not pos:
                    logger.info(f"Time exit: {key} was closed by the exit that was running; skipped")
                    continue
                await self._close_one_leg(key, pos, strategy, _send_exit_with_retries)
            finally:
                lock.release()

    async def _close_one_leg(self, key: str, pos, strategy: str, send_exit) -> None:
        """Send the time exit's market close for one leg (its exit lock is held by the caller)."""
        if not self._can_begin(_CLOSE_BEGIN_MIN_S, strategy):
            logger.warning(f"Time exit: {key} - no time left to send the close")
            self._deadline_unclosed.add(strategy)
            return
        qty = await self._own_close_qty(key, pos)
        if qty <= 0:
            held_id = await self._held_exit_completed(key, pos, strategy)
            if held_id:
                logger.info(
                    f"Time exit: {key} - already closed by its own exit order {held_id}; "
                    "nothing more to close"
                )
                self._eod_nothing_to_exit.add(key)
                return
            if key in self._eod_nothing_to_exit and self._eod_in_pass:
                # The broker net position is already flat: nothing to exit. Not a fault; the final
                # read classifies the leg (closed when the row is flat).
                logger.info(
                    f"Time exit: {key} - already flat at the broker (tracked {pos.quantity}); "
                    "no exit sent"
                )
                return
            logger.critical(
                f"Time exit: {key} - the broker position leaves nothing for this leg to "
                f"close (tracked {pos.quantity}); no order sent. Check the position book before the "
                "broker square-off."
            )
            return
        order = build_exit_order(
            symbol=pos.symbol,
            exchange=pos.exchange,
            quantity=qty,
            product=pos.product,
            strategy_tag=pos.strategy,
            direction=pos.direction,
        )
        from signal_engine.engine.main import DEADLINE_NOT_SENT, _exit_single_attempt, _exit_time_left

        token = _exit_time_left.set(lambda: self._work_left(strategy))
        once = _exit_single_attempt.set(True)  # one send attempt per leg, never resent
        self._eod_attempt_keys.add(key)
        try:
            result = await send_exit(order, pos)
        finally:
            _exit_single_attempt.reset(once)
            _exit_time_left.reset(token)
        if result.status == OrderStatus.SUCCESS:
            self._square_off_orders[key] = result.order_id
        elif result.message == DEADLINE_NOT_SENT:
            self._eod_attempt_keys.discard(key)  # nothing was sent
            logger.warning(f"Time exit: {key} - the close could not begin before the deadline")
            self._deadline_unclosed.add(strategy)
        else:
            logger.error(f"Time exit: close order for {key} not confirmed: {result.message}")

    async def _held_exit_completed(self, key: str, pos, strategy: str) -> str:
        """The leg's own held exit order id when ONE status read shows it complete, else "".

        Called only when the broker position leaves nothing for the leg to close. A leg whose
        own exit order (sent earlier in this pass, or adopted from the order book) has filled
        is closed, not a fault. Read-only: one fetch_order_status, no send, no cancel. Any
        other answer (no id, no time left, unreadable, working, rejected, cancelled) returns ""
        and the caller keeps its CRITICAL line. fetch_order_status returns "" on every API
        failure itself; the except is for anything else, so the close path never raises.
        """
        order_id = self._square_off_orders.get(key) or pos.exit_order_id
        if not order_id:
            return ""
        if not self._can_begin(_API_CALL_WORST_S, strategy):
            return ""
        try:
            status = str(await fetch_order_status(order_id, pos.strategy) or "").strip().lower()
        except Exception:
            logger.exception(
                f"Time exit: {key} - could not read the status of exit order {order_id}"
            )
            status = ""
        if not status:
            logger.warning(
                f"Time exit: {key} - could not read whether its exit order {order_id} was filled"
            )
            return ""
        return order_id if status in ("complete", "completed") else ""

    async def _own_close_qty(self, key: str, pos) -> int:
        """Shares to close for this leg: its tracked quantity, capped by what the broker's net
        position leaves for it once the other tracked legs still held are taken out.

        A leg whose stop already filled shows nothing left, so it is not sold a second time
        into a reversed position. An unreadable position closes the tracked quantity, which is
        what the stop that was just cancelled protected.
        """
        net = await fetch_net_position(pos.symbol, pos.strategy, pos.exchange or "NSE", pos.product)
        if net is None:
            logger.warning(f"Time exit: {key} position unreadable - closing the tracked quantity")
            return pos.quantity
        book = None
        others = 0
        if net == 0:
            self._eod_nothing_to_exit.add(key)  # readable and exactly flat: nothing to exit
        for k, p in self._positions.items():
            if (
                k == key
                or (p.symbol, p.exchange, p.product) != (pos.symbol, pos.exchange, pos.product)
            ):
                continue
            if k in self._square_off_orders or self._exit_uncertain(p):
                if book is None:
                    book = (
                        await fetch_orderbook()
                        if self._can_begin(_ORDERBOOK_READ_WORST_S, pos.strategy)
                        else None
                    ) or []
                if k in self._square_off_orders:
                    if self._close_complete(k, book):
                        continue  # the book shows its close complete: not another holder's
                elif self._uncertain_exit_filled(p, book):
                    continue  # its shares already left the broker's net: not another holder's
            others += p.quantity if p.direction == Direction.LONG else -p.quantity
        own = net - others
        own_in_direction = own if pos.direction == Direction.LONG else -own
        return min(pos.quantity, own_in_direction)

    @staticmethod
    def _exit_uncertain(pos) -> bool:
        """True when this leg's exit order timed out and is not yet settled."""
        uncertain = order_reconcile.get_uncertain(pos.strategy, pos.symbol)
        return uncertain is not None and uncertain.kind == "EXIT"

    @staticmethod
    def _uncertain_exit_filled(pos, book: list) -> bool:
        """True only when the order book shows this leg's uncertain exit COMPLETE.

        An uncertain exit may still be working, and its shares are then still in the broker's
        net. Counting them as gone would let another leg whose stop just filled sell them and
        reverse the position, so anything short of a complete order on the book keeps the old
        count. 2026-11-04 CGPOWER: the first leg's exit had filled (net 58 to 29) but stayed
        uncertain, so the second leg computed net 29 - 29 = 0 and sent nothing.
        """
        uncertain = order_reconcile.get_uncertain(pos.strategy, pos.symbol)
        if uncertain is None or uncertain.kind != "EXIT":
            return False
        since = uncertain.since.replace(microsecond=0)
        return bool(
            find_recent_complete_order_id(
                book, pos.symbol, uncertain.action, uncertain.quantity, since
            )
        )

    @staticmethod
    def _working_orders(
        book, strategies: set[str], symbols: set[str], held: frozenset = frozenset(),
        positions: dict | None = None,
    ) -> list[dict]:
        """Orders still working at the broker for the squared-off strategies.

        Matches the order's strategy tag; a row without one counts when it is an MIS order on a
        squared-off symbol (a stop we cannot attribute is treated as ours, the safe direction).
        `held` is {(strategy, SYMBOL)} of legs whose exit order may still fill: their orders are
        never listed, so they are never cancelled. `positions` (the tracked legs) adds the same
        protection for every kept leg, i.e. one that is not NSE+MIS (NSE+CNC or a leg the sender
        would refuse): the MIS time exit never closes it, so none of its tagged orders (stop, TP,
        any) is listed or cancelled.
        """
        working = []
        # Untagged rows: only the caller's own `held` pairs protect them.
        held_symbols = {sym for _, sym in held}
        # Untagged-stop trade-off (accepted by the owner). Untagged rows are listed only when their
        # product is MIS, and an untagged MIS row is attributed to the calling strategy (unchanged
        # from before Phase S). So the risk applies only to a kept leg whose BROKER ROW product is
        # MIS (for example BSE+MIS): if its stop is untagged, the calling strategy's pass can
        # cancel that stop, and the kept leg is then left with no stop and no exit. A kept NSE+CNC
        # leg's stop row has product CNC and is never listed by the untagged clause. The owner
        # accepted the BSE+MIS case as the lesser risk versus leaving the calling strategy's own
        # stop beside its exit.
        # Tagged orders: skipped only when the tagging strategy itself keeps a leg on that symbol.
        held = frozenset(held) | frozenset(
            (p.strategy, p.symbol.upper())
            for p in (positions or {}).values()
            if not is_mis_eod_leg(p.exchange, p.product)
        )
        for o in book or []:
            if not isinstance(o, dict):
                continue
            if held:
                row_symbol = str(o.get("symbol") or "").upper()
                row_tag = str(o.get("strategy") or "").strip()
                if row_tag:
                    if (row_tag, row_symbol) in held:
                        continue
                elif row_symbol in held_symbols:
                    continue
            status = str(o.get("order_status") or o.get("status") or "").lower()
            if status not in _WORKING_ORDER_STATUSES:
                continue
            tag = str(o.get("strategy") or "").strip()  # exact match after strip: no case folding
            if tag:
                if tag in strategies:
                    working.append(o)
            elif str(o.get("product", "")).upper() == "MIS" and str(o.get("symbol", "")).upper() in {
                s.upper() for s in symbols
            }:
                working.append(o)
        return working

    # unused by the EOD pass (frozen design); kept for existing tests; remove with them
    async def _confirm_orders_cancelled(
        self, mis_positions: dict, uncancelled: set[str], held: frozenset = frozenset()
    ) -> None:
        """After the flatten, confirm from the broker's ORDER BOOK that no order of the squared-off
        strategies is still working; a cancel API "success" is not taken as proof.

        A working order (or an unreadable order book) is re-cancelled up to _CANCEL_RETRIES times.
        If that cannot be confirmed, a critical line is logged, whether or not the
        positions are flat: a stop left working on a flat position can later open a reversed one.
        Cancels only: this never places an order.
        """
        strategies = {pos.strategy for pos in mis_positions.values()}
        symbols = {pos.symbol for pos in mis_positions.values()}
        if uncancelled:
            logger.warning(f"Time exit: cancel not acknowledged for {', '.join(sorted(uncancelled))}")
        cleared, detail = await self._clear_working_orders(strategies, symbols, held=held)
        if cleared:
            return
        logger.critical(
            f"Time exit: pending orders for {', '.join(sorted(strategies))} not confirmed cancelled "
            f"({detail}); a stop order may still be working and could open a new position - "
            "check the order book now"
        )

    # unused by the EOD pass (frozen design); kept for existing tests; remove with them
    async def _clear_working_orders(
        self, strategies: set[str], symbols: set[str], first_book: list | None = None,
        held: frozenset = frozenset(),
    ) -> tuple[bool, str]:
        """Re-cancel until the order book shows no working order of `strategies` on `symbols`.

        (True, "") once a readable book is clean; otherwise (False, what is still in doubt). A
        cancel API "success" is not taken as proof. Cancels only: this never places an order.
        `first_book` replaces the first read. Once the time-exit budget is gone no further read
        or cancel is made and the result is (False, ...).
        """
        _CANCEL_RETRIES = 3
        _CANCEL_WAIT = 2  # seconds
        working: list[dict] = []
        book = None
        budget_gone = False
        for attempt in range(_CANCEL_RETRIES + 1):
            needs_read = not (attempt == 0 and first_book is not None)
            if needs_read and not self._can_begin(_ORDERBOOK_READ_WORST_S, strategies):
                budget_gone = True
                break
            book = first_book if attempt == 0 and first_book is not None else await fetch_orderbook()
            working = self._working_orders(book, strategies, symbols, held, self._positions)
            if book is not None and not working:
                if attempt:
                    logger.info(f"Time exit: no working orders left for {', '.join(sorted(strategies))}")
                return True, ""
            if attempt == _CANCEL_RETRIES:
                break
            retry = {str(o.get("strategy") or "").strip() for o in working} & strategies or strategies
            logger.warning(
                "Time exit: "
                + ("order book unreadable" if book is None else f"{len(working)} order(s) still working")
                + f", re-cancelling ({attempt + 1}/{_CANCEL_RETRIES}) for {', '.join(sorted(retry))}"
            )
            if book is not None:
                # Cancel each working order by its id. The sandbox's cancelallorder once filtered
                # only "trigger_pending" and so skipped every SL/SL-M while reporting success
                # (2026-10-12: PAYTM's stop then opened a long at 15:12); the base
                # services/sandbox_service.py filter now includes "trigger pending". By id
                # anyway: a broker-wide cancel-all also cancels other strategies' orders
                # (BUG-019). An unreadable book cancels nothing; the next pass reads it again.
                await self._cancel_working_by_id(working, strategies)
            wait = _CANCEL_WAIT
            left = self._work_left(strategies)
            if left < wait:
                wait = max(0.0, left)  # a wait never runs past the deadline
            await asyncio.sleep(wait)

        prefix = _BUDGET_DETAIL + "; " if budget_gone else ""
        if book is None:
            return False, prefix + "the order book could not be read to confirm the cancel"
        return False, prefix + "still working: " + ", ".join(
            f"{o.get('symbol')} {o.get('action')} {o.get('pricetype') or o.get('price_type') or ''} "
            f"id={o.get('orderid') or o.get('order_id')}".strip()
            for o in working
        )

    async def _alert_held_exits(self, held: list) -> None:
        """The one time-exit log line per strategy and pass for legs whose exit result is not known."""
        for strategy in sorted({p.strategy for _, p in held}):
            if strategy in self._skip_alerted:
                continue  # this strategy's line for the pass has already been logged
            self._skip_alerted.add(strategy)
            names = sorted({p.symbol for _, p in held if p.strategy == strategy})
            logger.critical(
                f"Time exit: exit order result not known for {strategy}: {', '.join(names)}; held. "
                "Do not exit by hand while it may still fill. The 14:55 square-off closes anything "
                "left open."
            )

    # unused by the EOD pass (frozen design); kept for existing tests; remove with them
    async def _unverified_at_deadline(self, left_open: set, still_open: list, unverified: list) -> set:
        """The hard deadline came before every close could be checked.

        Those positions are not claimed closed: they stay tracked and open in the result, and the
        poll books them when the position book shows them flat. One log line lists them.
        """
        keys = {k for k, _ in still_open} | {k for k, _ in unverified}
        symbols = ", ".join(sorted({pos.symbol for _, pos in still_open + unverified})) or "the closed positions"
        logger.error(
            f"Time exit: closes not verified before the hard deadline: {symbols}. The close orders "
            "were sent. Check the position book now; the broker square-off at 14:55 closes "
            "anything still open."
        )
        return left_open | keys

    async def _square_off_filled(self, key: str, pos) -> bool:
        """True when the order the square-off sent for this leg has a fill.

        The leg's own order is the proof on a shared symbol: the net position stays non-zero
        while another strategy still holds it, so a zero net cannot be the test there.
        """
        order_id = self._square_off_orders.get(key)
        return bool(order_id and await fetch_order_fill_price(order_id, pos.strategy))

    @staticmethod
    async def _report_unverified_close(positions: list) -> None:
        symbols_str = ", ".join(pos.symbol for pos in positions)
        logger.error(
            f"Time exit: could not read the broker position for {symbols_str}; "
            "treated as closed, not confirmed - check the position book now"
        )

    async def _book_time_exit_trades(
        self, mis_positions: dict, _settings, started: datetime, still_open: set = frozenset()
    ) -> None:
        """Distribute the time-exit P&L across MIS positions and clear them.

        Every read is gated on the hard deadline by itself. A read that does not fit is treated
        as an unreadable one (no portfolio delta, no prices, an empty book); a leg whose fill
        price cannot be read in time stays tracked, and the poll books it afterwards.
        """
        if self._can_begin(_API_CALL_WORST_S, hard_only=True):
            time_exit_pnl, current_realised = await self._advance_realised_baseline()
        else:
            logger.warning("Time exit: no time left to read the realised P&L; the poll books the closes")
            time_exit_pnl = 0.0
        if time_exit_pnl != 0:
            self._day_pnl += time_exit_pnl
            logger.info(f"Time exit PnL captured: {time_exit_pnl:,.2f}")

        # Attribute P&L per position from its own closing price (the position book's ltp for a
        # closed position is the execution price in ANALYZE mode). Splitting the portfolio
        # delta equally, as this used to, gave every position the average of all of them.
        # Positions with no usable price share what is left of the delta equally.
        priced = (
            await self._time_exit_leg_pnls(mis_positions)
            if self._can_begin(_ORDERBOOK_READ_WORST_S, hard_only=True) else {}
        )
        unpriced = [k for k in mis_positions if k not in priced]
        leftover = time_exit_pnl - sum(
            priced[k] for k in priced
        )  # priced legs are only the closing leg; realised partials are added in booking
        shared = leftover / len(unpriced) if unpriced else 0.0

        book = (
            await fetch_orderbook() if self._can_begin(_ORDERBOOK_READ_WORST_S, hard_only=True) else None
        ) or []
        used_order_ids: set[str] = set()
        deferred: list[str] = []

        # Clear only MIS positions and update risk engine
        for key, pos in mis_positions.items():
            with logger.contextualize(symbol=pos.symbol):
                if self._positions.get(key) is not pos or pos.exit_pending:
                    # Already booked, or being booked right now, by another path (the poll or a
                    # signal exit): booking it here too would write the same close twice.
                    logger.info(f"Time exit: {key} is booked or being booked elsewhere - skipping")
                    continue
                if key not in still_open and not self._can_begin(_FILL_READ_WORST_S, hard_only=True):
                    # Its fill price cannot be read before the deadline: left tracked, the poll
                    # books it from the position book.
                    logger.warning(f"Time exit: {key} - no time left to read its fill; the poll books it")
                    deferred.append(pos.symbol)
                    continue
                await self._book_one_time_exit(
                    key, pos, priced.get(key, shared), _settings,
                    book=book, started=started, confirmed_closed=key not in still_open,
                    used_order_ids=used_order_ids,
                )
        if deferred:
            logger.warning(
                "TIME EXIT: the time exit reached its 14:54:30 cut-off before it could book "
                f"{', '.join(deferred)}. They are booked by the next position check."
            )

    async def _time_exit_leg_pnls(self, mis_positions: dict) -> dict:
        """Closing-leg P&L per tracked key from the position book's closing prices."""
        book = await fetch_positionbook()
        if not book:
            return {}
        try:
            book_data = _index_positionbook(book)
        except (TypeError, ValueError, AttributeError) as exc:
            # A malformed row/quantity: no closing prices from this read. The pass goes on; the
            # final verification has already classified the affected legs "unverifiable".
            logger.critical(
                f"EOD closing-price read malformed ({exc!r}): positionbook unusable for P&L; "
                "no P&L priced from it, no leg treated as flat"
            )
            return {}
        out = {}
        for key, pos in mis_positions.items():
            entry = _entry_for_position(book_data, pos)
            base = pos.fill_price if pos.fill_price > 0 else pos.entry_price
            if entry is None or entry.quantity != 0 or not entry.ltp or base <= 0:
                continue
            out[key] = leg_pnl(pos.direction, base, entry.ltp, pos.quantity)
        return out

    async def _time_exit_order(
        self, book: list, pos, started: datetime, used_order_ids: set
    ) -> tuple[str, "float | None"]:
        """The order that closed `pos` at the square-off and its fill, from the orderbook.

        The square-off's own order for the leg when it sent one. Otherwise (an order that came
        back unconfirmed) the closing order is found the way a timed-out exit is: the complete
        order on this symbol, opposite action and remaining quantity placed since the
        square-off began.
        """
        own = self._square_off_orders.get(self._key(pos.symbol, pos.strategy))
        if own:
            used_order_ids.add(own)
            return own, await fetch_order_fill_price(own, pos.strategy) or None
        action = "SELL" if pos.direction == Direction.LONG else "BUY"
        order_id = find_recent_complete_order_id(
            book, pos.symbol, action, pos.quantity, started, frozenset(used_order_ids)
        )
        if not order_id:
            return "", None
        used_order_ids.add(order_id)
        return order_id, await fetch_order_fill_price(order_id, pos.strategy) or None

    async def _book_one_time_exit(
        self, key: str, pos, per_pos_pnl: float, _settings, *,
        book: list = (), started: "datetime | None" = None, confirmed_closed: bool = True,
        used_order_ids: "set | None" = None,
    ) -> None:
        """Record one force-closed MIS position and drop it from the tracker.

        The closing EXIT row goes through the same writer as every other full close, with the
        TIME exit type and the order lineage the orderbook gives. No row is written for a
        position the broker still holds: a row would claim a close that did not happen.
        """
        if not confirmed_closed:
            # The broker still holds it. Deleting the entry leaves a live position with no stop
            # and nothing watching it (2026-11-04 CGPOWER, open about 30 minutes until the
            # sandbox square-off). Keep it tracked so the poll and the uncertain-exit watch
            # still manage it, and write no close, count no trade and send no "closed" message.
            logger.error(
                f"Time exit: {pos.symbol} [{pos.strategy}] is still open at the broker - "
                "kept tracked, no close recorded"
            )
            # No further exit may be sent for it on its own initiative: the close may be on its
            # way, and the poll books it when the broker position reads flat.
            pos.time_exit_left_open = True
            return
        base_price = _break_even_base(pos)
        order_id, exit_fill = (
            await self._time_exit_order(
                list(book), pos, started, used_order_ids if used_order_ids is not None else set()
            )
            if started is not None else ("", None)
        )
        if exit_fill and base_price > 0:
            per_pos_pnl = leg_pnl(pos.direction, base_price, exit_fill, pos.quantity)
        total_pnl = pos.realized_pnl + per_pos_pnl
        exit_types = pos.exit_types[:] + ["TIME"]
        r = _compute_r(total_pnl, pos.original_quantity or pos.quantity, base_price, pos.sl)
        self._completed_trades.append(
            TradeRecord(
                symbol=pos.symbol,
                direction=pos.direction.value,
                strategy=pos.strategy,
                entry_price=base_price,
                exit_price=exit_fill,
                original_qty=pos.original_quantity or pos.quantity,
                total_pnl=total_pnl,
                r_multiple=r,
                exit_types=exit_types,
            )
        )
        self._save_close_row(
            pos,
            exit_price=exit_fill,
            total_pnl=total_pnl,
            exit_types=exit_types,
            order_id=order_id,
            extra_context={
                "exit_class": "TIME_EXIT",
                "entry_order_id": pos.entry_order_id,
                "exit_order_id": order_id,
                "exit_fill": exit_fill,
            },
        )
        # The risk counters take this closing leg only: earlier legs were booked when they filled.
        self._risk_engine.record_close(pnl=per_pos_pnl, strategy=pos.strategy, symbol=pos.symbol)
        self._day_trades += 1
        self._day_time_exits += 1
        logger.info(f"Time exit: cleared tracker entry {key}")
        del self._positions[key]

    def _reset_day_counters(self) -> None:
        """Clear day summary state so the next session starts from zero."""
        self._day_trades = 0
        self._day_wins = 0
        self._day_losses = 0
        self._day_time_exits = 0
        self._day_pnl = 0.0
        self._day_no_progress_exits = 0
        self._chop_tightener_logged = False
        # _day_summary_date is deliberately NOT cleared here. This runs immediately after
        # time_exit_all() has sent the summary, so clearing it would disarm the one-shot
        # guard for the rest of the day and let the next empty-book moment send a second,
        # zeroed summary contradicting the first. The date itself is what ends the day.
        self._completed_trades = []

    async def _advance_realised_baseline(self) -> tuple[float, float]:
        """(delta since the last snapshot, the new snapshot) of the broker's realised P&L.

        A failed read books no delta and keeps the last good baseline, so the close it missed
        is picked up by the next good read instead of the whole day's figure.
        """
        current = await fetch_realised_pnl()
        if current is None:
            logger.warning(
                f"Realised P&L unreadable; booking no portfolio delta, baseline stays "
                f"{self._last_realised_pnl:,.2f}"
            )
            return 0.0, self._last_realised_pnl
        delta = current - self._last_realised_pnl
        self._last_realised_pnl = current
        return delta, current

    async def _load_realised_baseline(self) -> None:
        """Snapshot the day's starting realised P&L, retrying a failed read."""
        for attempt in range(_BASELINE_READ_ATTEMPTS):
            current = await fetch_realised_pnl()
            if current is not None:
                self._last_realised_pnl = current
                return
            if attempt + 1 < _BASELINE_READ_ATTEMPTS:
                await asyncio.sleep(_BASELINE_RETRY_SECONDS)
        logger.error(
            f"Realised P&L unreadable at startup after {_BASELINE_READ_ATTEMPTS} attempts; "
            f"baseline stays {self._last_realised_pnl:,.2f} - the first portfolio-delta close "
            "may include earlier realised P&L"
        )

    async def start(self) -> None:
        """Start the polling loop. Runs until stop() is called."""
        self._running = True
        await self._load_realised_baseline()
        logger.info(f"Position tracker started (poll every {self._poll_interval}s)")

        while self._running:
            try:
                if self._positions:
                    await self.check_positions()
                elif order_reconcile.all_uncertain():
                    await self._sweep_holds_only()
                self._last_poll_ok_at = datetime.now(IST)
                await self._note_poll_ok()
            except Exception:  # noqa: BLE001 - CancelledError is a BaseException and still ends the loop
                logger.exception("Position tracker poll failed; retrying at the next interval")
                await self._note_poll_failed()
            await asyncio.sleep(self._poll_interval)

    async def _sweep_holds_only(self) -> None:
        """No tracked position, but an unresolved order is held: sweep it (the rest of the poll is moot)."""
        await self._check_mode_flip()
        from signal_engine.engine import mode_guard

        if mode_guard.mode_halted():
            self._log_standdown()
            return
        try:
            from signal_engine.engine.main import sweep_unresolved_orders

            await sweep_unresolved_orders(entry_only=True)
        except Exception:  # noqa: BLE001 - the sweep must never break the poll
            logger.exception("Sweep of unresolved orders failed")

    @property
    def last_poll_ok_at(self) -> datetime | None:
        """IST time of the last poll that finished without an error, None before the first."""
        return self._last_poll_ok_at

    @staticmethod
    def _log_poll_alert(event: str, text: str, level: str = "ERROR") -> None:
        """Log a poll-supervision event; it never raises, so it can never stall the loop.

        A failure is ERROR. A recovery is INFO: it reports good news and must not be counted
        with the errors.
        """
        logger.log(level, f"Tracker poll alert ({event}): {text}")

    async def _note_poll_failed(self) -> None:
        self._poll_failures += 1
        now = time.monotonic()
        last = self._poll_last_alert_at
        if last is not None and now - last < _POLL_ALERT_INTERVAL_S:
            return
        self._poll_last_alert_at = now
        self._poll_alerted = True
        self._log_poll_alert(
            "tracker_poll_failed",
            "Position tracker check failed and is being retried. Open positions keep their "
            "broker stop-loss orders, but closes and missing stops are not being detected "
            "until it recovers. Check the engine log.",
        )

    async def _note_poll_ok(self) -> None:
        self._poll_failures = 0
        if not self._poll_alerted:
            return
        self._poll_alerted = False
        self._poll_last_alert_at = None
        self._log_poll_alert(
            "tracker_poll_recovered",
            "Position tracker is checking positions again. Closes and missing stops are "
            "being detected.",
            level="INFO",
        )

    def stop(self) -> None:
        """Signal the polling loop to stop."""
        self._running = False
        logger.info("Position tracker stopped")


class TimeExitScheduler:
    """Schedules a one-shot time exit at a fixed IST time each trading day.

    Checks the clock every 30 seconds. When the configured time (e.g., 15:00 IST)
    is reached, calls tracker.time_exit_all() to close positions and cancel orders.
    Fires once per day — resets at midnight IST.
    """

    def __init__(
        self, tracker: PositionTracker, hour: int, minute: int, overrides: dict | None = None
    ):
        self._tracker = tracker
        self._hour = hour
        self._minute = minute
        # strategy -> (hour, minute) for MIS strategies with their own EOD time. Strategies
        # without one run at the global time. Empty = one global pass, exactly as before.
        self._overrides = {k: tuple(v) for k, v in (overrides or {}).items() if tuple(v) != (hour, minute)}
        self._running = False
        self._fired_today: set[tuple[int, int]] = set()  # per distinct time, in memory only
        self._last_date = datetime.now(IST).date()

    def _groups(self) -> list[tuple[tuple[int, int], dict]]:
        """Distinct times, earliest first, each with the pass arguments for its strategies."""
        times = sorted({(self._hour, self._minute), *self._overrides.values()})
        if not self._overrides:
            return [(times[0], {})]
        out = []
        for t in times:
            own = {s for s, v in self._overrides.items() if v == t}
            kwargs: dict = {}
            if own:
                kwargs["only"] = own
            if t == (self._hour, self._minute):
                kwargs = {"exclude": set(self._overrides)}
            out.append((t, kwargs))
        final = times[-1]
        for t, kw in out:
            if len(out) > 1:
                kw["final"] = t == final
        return out

    async def start(self) -> None:
        self._running = True
        logger.info(f"Time exit scheduler started: {self._hour:02d}:{self._minute:02d} IST")

        started_hm: tuple[int, int] | None = None
        while self._running:
            now = datetime.now(IST)
            if started_hm is None:
                started_hm = (now.hour, now.minute)  # this process's first look at the clock

            # Reset fired flags on new day
            if now.date() != self._last_date:
                self._fired_today = set()
                self._last_date = now.date()

            # One pass per distinct time, earliest first. A time already passed when the scheduler
            # starts (late start, restart) runs once as a catch-up; a fired time never runs again today.
            for t, kwargs in self._groups():
                if t in self._fired_today or (now.hour, now.minute) < t:
                    continue
                if (now.hour, now.minute) >= (t[0], t[1] + 5) or now.hour > t[0]:
                    # Distinguish: catch-up during market hours vs system woke from sleep after close
                    past_market_close = now.hour > 15 or (now.hour == 15 and now.minute >= 30)
                    if past_market_close:
                        logger.warning(
                            f"Time exit catch-up at {now.strftime('%H:%M')} IST: market already closed (15:30). "
                            f"Engine was likely suspended (system sleep). "
                            f"Broker auto-square-off should have closed open MIS positions at 15:20. "
                            f"Running tracker cleanup."
                        )
                    else:
                        logger.info("Time exit: past configured time, firing catch-up exit")
                else:
                    logger.info(
                        f"Time exit triggered at {now.strftime('%H:%M')} IST "
                        f"(configured: {t[0]:02d}:{t[1]:02d})"
                    )
                self._tracker._eod_time = f"{t[0]:02d}:{t[1]:02d}"  # label for the summary line
                # A process that started at or after this time cannot know whether an earlier
                # process already ran the pass: the pass then looks for earlier exit attempts.
                self._tracker._eod_catch_up = started_hm >= t
                await self._fire(**kwargs)
                self._fired_today.add(t)

            await asyncio.sleep(5)

    async def _fire(self, **scope) -> None:
        """Run the time exit once. A failure is logged, never raised.

        This loop runs as an unawaited task, so a raised exception would end it silently. The
        exit is not retried here: positions it did not close are left to the 14:55
        openAlgoSquareOff task and the broker's own square-off.
        """
        try:
            await self._tracker.time_exit_all(**scope)
        except Exception as exc:  # noqa: BLE001 - the scheduler must outlive one failed exit
            logger.exception(
                "TIME EXIT ERROR: the scheduled time exit failed. Positions and stop orders may "
                "still be open - check the position book now."
            )
            self._record_failed_day(type(exc).__name__, final=bool(scope.get("final", True)))

    def _record_failed_day(self, failure: str, final: bool) -> None:
        """Log the day summary with operational=FAIL from the partial totals, then clear them.

        No order is sent and nothing is retried. Never raises: the scheduler must outlive it.
        """
        try:
            self._tracker._eod_day_summary(failure=failure, keep_failed=not final)
        except Exception:  # noqa: BLE001
            logger.exception("EOD DAY SUMMARY could not be written after a failed time exit")

    def stop(self) -> None:
        self._running = False
        logger.info("Time exit scheduler stopped")
