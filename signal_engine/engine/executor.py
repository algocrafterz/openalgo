"""Order construction and OpenAlgo API integration."""

import asyncio
import math
import time
import weakref
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import httpx
from loguru import logger

from signal_engine.engine import mode_guard
from signal_engine.common.config import resolved_product, settings
from signal_engine.features.instruments import safe_tick
from signal_engine.engine.models import Action, Direction, Order, OrderStatus, Signal, TradeResult
from signal_engine.common.timeutils import IST

# Float noise allowance when dividing a price by its tick (2079.7 / 0.1 is 20796.999999999996).
_TICK_EPS = 1e-9

#: Order statuses that can still execute. Matches tracker's working-order set.
_LIVE_ORDER_STATUSES = frozenset({"trigger pending", "open", "pending", "partially filled"})
_STOP_PRICE_TYPES = frozenset({"SL-M", "SL"})

#: (strategy, symbol, action) of stop submissions that timed out and were never resolved against
#: the order book. The next place_sl_order for the key reconciles before it sends anything.
class _UnconfirmedRegistry:
    """Set-like registry whose entries expire, so a stop that never landed cannot block the
    same strategy/symbol/side forever (including a fresh entry on a later day)."""

    def __init__(self, ttl_s: float = 1800.0) -> None:
        self._ttl = ttl_s
        self._at: dict[tuple[str, str, str], float] = {}

    def _expire(self) -> None:
        now = time.monotonic()
        for k in [k for k, t in self._at.items() if now - t > self._ttl]:
            del self._at[k]

    def add(self, key) -> None:
        self._at[key] = time.monotonic()

    def discard(self, key) -> None:
        self._at.pop(key, None)

    def clear(self) -> None:
        self._at.clear()

    def __contains__(self, key) -> bool:
        self._expire()
        return key in self._at

    def __bool__(self) -> bool:
        self._expire()
        return bool(self._at)


_UNCONFIRMED_SL = _UnconfirmedRegistry()

#: Order states the broker reports for an order that will never execute.
_DEAD_ORDER_STATUSES = frozenset({"cancelled", "canceled", "rejected", "expired"})


@dataclass
class _PendingDuplicate:
    """A strategy/symbol/side whose duplicate protective stops are not yet proved gone."""

    keep_id: str  # the stop to keep; "" = none chosen yet, the resolver picks one live stop
    last_try: float = 0.0
    since: float = 0.0  # time.monotonic() when first recorded
    failures: int = 0  # consecutive resolver passes that could not prove the key clean
    alerted: bool = False  # an operator alert for this key has been handed out
    # The kept id an in-flight refusal cleared (reset_keep). Preferred only when the resolver
    # must choose one of several live stops, so a tracked stop is never the one cancelled.
    prior_keep: str = ""


class _PendingDuplicateRegistry:
    """Stops that may be duplicated and were not proved removed by a fresh order-book read.

    A cancel request that fails or times out says nothing about the order, so a duplicate that
    cannot be proved gone stays here and resolve_pending_duplicate_stops() retries it. Entries
    only leave when a book read shows no live duplicate. Bounded by strategies x symbols x 2.
    """

    def __init__(self) -> None:
        self._items: dict[tuple, _PendingDuplicate] = {}

    def add(self, key, keep_id: str = "") -> None:
        entry = self._items.get(key)
        if entry is None:
            self._items[key] = _PendingDuplicate(keep_id=keep_id, since=time.monotonic())
        elif keep_id:
            entry.keep_id = keep_id

    def reset_keep(self, key) -> None:
        """Forget the kept stop id of this key's entry (a new in-flight episode started).

        The forgotten id is remembered as prior_keep: when several stops are live the resolver
        keeps it (if it is still live) instead of the first one in the book.
        """
        entry = self._items.get(key)
        if entry is not None:
            if entry.keep_id:
                entry.prior_keep = entry.keep_id
            entry.keep_id = ""

    def get(self, key) -> "_PendingDuplicate | None":
        return self._items.get(key)

    def discard(self, key) -> None:
        self._items.pop(key, None)

    def keys(self) -> list:
        return list(self._items)

    def clear(self) -> None:
        self._items.clear()

    def __contains__(self, key) -> bool:
        return key in self._items

    def __bool__(self) -> bool:
        return bool(self._items)


_PENDING_DUPLICATE_STOPS = _PendingDuplicateRegistry()

#: Minimum gap between cleanup retries for one key (the order book endpoint is rate limited).
_DUPLICATE_RETRY_INTERVAL_S = 15.0

#: Resolver passes that fail in a row before the key is escalated to the operator.
_ESCALATE_AFTER_FAILURES = 3

#: How long a key may stay pending only because its kept stop has not shown up on the book. After
#: that the key is dropped with an error log; the tracker's periodic audit re-flags real duplicates.
_KEEP_LAG_TTL_S = 600.0

#: place_sl_order result message for "an earlier submission is unresolved, nothing was sent".
HOLD_MESSAGE = "earlier SL submission unresolved; held"

#: (strategy, symbol, action) -> time.monotonic() of the last stop submission whose outcome is
#: UNKNOWN (timed out, nothing visible on the book). It may still land, so a new cycle waits
#: _RESEND_GRACE_S before sending again, and one cycle sends at most _MAX_UNKNOWN_SENDS such
#: submissions. A CONFIRMED failure (rejection, HTTP error) is not counted: retrying it cannot
#: duplicate anything. INFY 2026-10-15: five unknown sends per call plus the tracker's retries
#: left nine live stops on a 48-share position. Both values are policy candidates, tested by
#: patching them, not production-tuned numbers.
_LAST_UNKNOWN_SEND: dict[tuple, float] = {}
_RESEND_GRACE_S = 25.0
_MAX_UNKNOWN_SENDS = 2

#: (strategy, symbol, action) -> time.monotonic() of the FIRST in-flight refusal of the current
#: episode. The core refused a send because an identical stop is still being placed, which proves
#: an earlier copy is pending. Never refreshed by later refusals, so the hold below is bounded.
_INFLIGHT_SEEN: dict[tuple, float] = {}

#: How long an in-flight stop is believed to be still pending. Equal to the sandbox's
#: INFLIGHT_MAX_AGE_SECONDS (sandbox/order_manager.py:49); copied, not imported. After this the
#: core itself stops refusing, so the hold ends and normal clearing/re-sending resumes.
_INFLIGHT_HOLD_S = 300.0

#: Start of the core's refusal of an identical order still being placed
#: (sandbox/order_manager.py INFLIGHT_REJECTION_PREFIX). Same test as main._is_inflight_rejection.
_INFLIGHT_REJECTION_MARKER = "duplicate order in flight"


def is_inflight_rejection(result: TradeResult) -> bool:
    """Did the core refuse this send because an identical copy is still being placed?"""
    return result.status == OrderStatus.REJECTED and (
        result.inflight is True or _INFLIGHT_REJECTION_MARKER in (result.message or "").lower()
    )


def _inflight_pending(key) -> bool:
    """True while an in-flight refusal proves an earlier stop may still be landing.

    Only _INFLIGHT_SEEN counts. A plain timeout (_LAST_UNKNOWN_SEND alone) keeps today's
    behaviour: the resolver clears its flag on an empty book.
    """
    stamp = _INFLIGHT_SEEN.get(key)
    return stamp is not None and time.monotonic() - stamp < _INFLIGHT_HOLD_S

#: (strategy, symbol, action) -> when the first unresolved submission of the current episode began.
#: A stop that landed AND fired after that moment is adopted instead of replaced.
_EPISODE_START: dict[tuple, datetime] = {}

#: Keys the time exit marked unconfirmed (tracker._mark_stop_unconfirmed). The duplicate-stop
#: resolver keeps their _UNCONFIRMED_SL flag even when the book shows 0 or 1 live stop, so the
#: next place_sl_order reads the book and adopts a late stop before any send.
_SCAN_BEFORE_CLEAR: set[tuple] = set()

# ---------------------------------------------------------------------------------------------
# Position episodes (BUG-042 re-entry). An episode is one position's unresolved stop submissions;
# its owner is the entry order id of the position the stop protects ("" = unknown: a legacy
# caller or a restored position without an entry id, which keeps the old behaviour exactly).
# All of this is in memory: a restart forgets it.
# ---------------------------------------------------------------------------------------------

#: (strategy, symbol, action) -> owner of the current unresolved episode.
_EPISODE_OWNER: dict[tuple, str] = {}


@dataclass
class _EpisodeShape:
    """Exchange, product and the (quantity, trigger) of every unknown-outcome send of an episode."""

    exchange: str
    product: str
    shapes: list


#: (strategy, symbol, action) -> what the current episode sent with an unknown outcome.
_EPISODE_SHAPES: dict[tuple, _EpisodeShape] = {}

#: (strategy, symbol, action) -> (owner, order id) of the last stop confirmed or adopted for a
#: position. The entry bracket is placed before tracker.register, so the tracker alone cannot
#: say which stop protects a new position; the stray resolver never cancels this id.
_EPISODE_STOP: dict[tuple, tuple[str, str]] = {}


@dataclass
class RetiredEpisode:
    """An in-flight stop episode whose position is gone or replaced; its copy may still land."""

    owner: str
    start: datetime
    quantity: int
    trigger: float
    inflight_since: float  # time.monotonic() of its first in-flight refusal
    retired_at: float  # time.monotonic()
    exchange: str = ""
    product: str = ""
    shapes: tuple = ()  # every (quantity, trigger) it sent with an unknown outcome
    settled: bool = False  # its landed copy was cancelled, filled or adopted


#: (strategy, symbol, action) -> retired in-flight episodes still watched for a late stop.
_STRAY_WATCH: dict[tuple, list[RetiredEpisode]] = {}
_STRAY_WATCH_TTL_S = 1800.0  # same bound as _UnconfirmedRegistry
_STRAY_WATCH_MAX = 4  # per key; the oldest is dropped first

#: (strategy, symbol, action) -> (new owner, retired episode) when a new position needs a stop
#: of exactly the shape a retired episode may still land (the core refuses the copy meanwhile).
_COLLISION: dict[tuple, tuple[str, RetiredEpisode]] = {}


@dataclass(frozen=True)
class AdoptionRecord:
    """A stop placed for one entry that now protects another (audited carry-over)."""

    order_id: str
    from_owner: str
    to_owner: str
    quantity: int
    trigger: float
    at: datetime


_ADOPTION_AUDIT: list[AdoptionRecord] = []
_ADOPTION_AUDIT_MAX = 200

#: Stray-stop resolver state: ids a flat key showed on the previous pass (two-pass rule), failed
#: passes per key, and keys already escalated (escalations() hands them out once).
_STRAY_SEEN: dict[tuple, set] = {}
_STRAY_FAILURES: dict[tuple, int] = {}
_STRAY_ALERTED: set[tuple] = set()

#: A broker order stamp this many seconds before an episode start still counts as after it.
_STAMP_SKEW_S = 2.0


@dataclass(frozen=True)
class PositionStop:
    """What the stray resolver needs to know about a tracked position's stop."""

    owner: str
    quantity: int
    trigger: float
    sl_order_id: str = ""


@dataclass(frozen=True)
class StrayAction:
    """One stray-stop decision: seen, cancelled, filled, unresolved or escalate_only."""

    key: tuple
    order_id: str
    action: str


#: loop -> {(strategy, symbol, action): Lock}. Locks bind to the loop that first waits on them,
#: so they are kept per loop; one stop submission per key runs at a time.
_STOP_LOCKS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _stop_lock(key) -> asyncio.Lock:
    locks = _STOP_LOCKS.setdefault(asyncio.get_running_loop(), {})
    lock = locks.get(key)
    if lock is None:
        lock = locks[key] = asyncio.Lock()
    return lock


def _end_episode(key) -> None:
    _EPISODE_START.pop(key, None)
    _LAST_UNKNOWN_SEND.pop(key, None)
    _INFLIGHT_SEEN.pop(key, None)
    _EPISODE_OWNER.pop(key, None)
    _EPISODE_SHAPES.pop(key, None)
    _COLLISION.pop(key, None)
    if key in _SCAN_BEFORE_CLEAR:
        # The stop was scanned for and adopted or sent; the resolver's pass has settled the key
        # unless it is still pending, in which case it clears the flag itself on a later pass.
        _SCAN_BEFORE_CLEAR.discard(key)
        if key not in _PENDING_DUPLICATE_STOPS:
            _UNCONFIRMED_SL.discard(key)


def _clear_unconfirmed(key) -> None:
    """Drop the unconfirmed flag, except for a key the time exit marked: that one stays until
    place_sl_order has read the book and adopted a stop that landed (it ends the episode)."""
    if key in _SCAN_BEFORE_CLEAR and key in _UNCONFIRMED_SL:
        return
    _SCAN_BEFORE_CLEAR.discard(key)
    _UNCONFIRMED_SL.discard(key)
    # The in-flight stamp belongs to the flag it was set for: a stale stamp would hold a later
    # plain timeout of this key for up to _INFLIGHT_HOLD_S instead of the normal grace.
    _INFLIGHT_SEEN.pop(key, None)


def _note_episode(key, owner: str, order: Order) -> None:
    """Record the owner and the shape of an unknown-outcome send of the current episode."""
    _EPISODE_OWNER.setdefault(key, owner)
    info = _EPISODE_SHAPES.get(key)
    if info is None:
        info = _EPISODE_SHAPES[key] = _EpisodeShape(order.exchange, order.product, [])
    shape = (int(order.quantity), float(order.trigger_price))
    if shape not in info.shapes:
        info.shapes.append(shape)


# ---------------------------------------------------------------------------------------------
# BUG-059 (KOTAKBANK [ORB-PY] 2026-12-04): a runner stop re-placement whose outcome is unknown.
# SANDBOX ONLY: every rule below is active only while sandbox_stop_rules() is True. On a live
# broker (or before startup has resolved the mode, or after a mode flip) the code paths are the
# ones that ran before this change. Rules, decided by the owner:
#   - an existing live stop of the position's quantity is adopted, even at an older, looser level;
#   - a valid protective stop is never cancelled to obtain a tighter one;
#   - the live stop quantity of a leg never exceeds the position: a surplus copy is removed only
#     through the verified duplicate sweep, which never cancels the stop it keeps;
#   - a live stop larger than the position (it would over-sell) is not a valid protective stop.
# All of this is in memory, like the episode state above: a restart forgets it.
# ---------------------------------------------------------------------------------------------

#: order id -> trigger of a stop the BUG-059 rules adopted in place of the requested level. The
#: caller reads it once (adopted_stop_level) and moves its tracked level to the stop that works.
_ADOPTED_LEVEL: dict[str, float] = {}
_ADOPTED_LEVEL_MAX = 200


def sandbox_stop_rules() -> bool:
    """True when the BUG-059 stop rules apply: the engine started against the sandbox (analyze
    mode) and OpenAlgo has not changed mode since. An unknown mode, live, or a flip is False."""
    return mode_guard.startup_phase() == "analyze" and not mode_guard.mode_halted()


def stop_outcome_unknown(
    strategy_tag: str, symbol: str, direction: "Direction", quantity: int, sl_price: float
) -> bool:
    """Read-only: was a stop of exactly this quantity and level sent in the current, unresolved
    episode with an outcome nobody knows (a timeout, or a refusal because it is still in flight)?

    Call it straight after place_sl_order returns, with nothing awaited in between, so the
    registries are the ones that call left. A clear refusal with no unknown send is False.
    """
    action = Action.SELL if direction == Direction.LONG else Action.BUY
    key = (strategy_tag.upper(), symbol.upper(), action.value)
    trigger = round_to_tick(sl_price, "up" if direction == Direction.LONG else "down")
    info = _EPISODE_SHAPES.get(key)
    if key not in _UNCONFIRMED_SL or info is None:
        return False
    return any(int(q) == int(quantity) and _trigger_matches(t, trigger) for q, t in info.shapes)


def adopted_stop_level(order_id: str) -> float | None:
    """The trigger of a stop adopted in place of the requested level, once; None otherwise."""
    return _ADOPTED_LEVEL.pop(order_id, None) if isinstance(order_id, str) and order_id else None


def _episode_hold_open(key) -> bool:
    """The current episode has an unknown-outcome send that may still land (sandbox rules)."""
    info = _EPISODE_SHAPES.get(key)
    if key not in _UNCONFIRMED_SL or info is None or not info.shapes:
        return False
    last = max(_INFLIGHT_SEEN.get(key, float("-inf")), _LAST_UNKNOWN_SEND.get(key, float("-inf")))
    return time.monotonic() - last < _INFLIGHT_HOLD_S


def _row_shape(row: dict) -> tuple[int, float] | None:
    try:
        return int(row.get("quantity", 0)), float(row.get("trigger_price", 0) or 0)
    except (TypeError, ValueError):
        return None


def _is_episode_copy(key, row: dict) -> bool:
    """The live stop row matches a shape the current episode sent with an unknown outcome."""
    info = _EPISODE_SHAPES.get(key)
    shape = _row_shape(row)
    if info is None or shape is None:
        return False
    return any(q == shape[0] and _trigger_matches(shape[1], t) for q, t in info.shapes)


def _is_retired_copy(key, row: dict) -> bool:
    """The row matches a shape of a retired episode (an earlier position's stop, BUG-042): it is
    never adopted here; the stray resolver and the audited carry-over own it."""
    shape = _row_shape(row)
    if shape is None:
        return False
    return any(
        q == shape[0] and _trigger_matches(shape[1], t)
        for ep in _STRAY_WATCH.get(key, [])
        if not ep.settled
        for q, t in (ep.shapes or ((ep.quantity, ep.trigger),))
    )


def _valid_stop_to_keep(
    key, rows: list[dict], quantity: int, exclude: str = "", owner: str = ""
) -> dict | None:
    """The live stop of the position's quantity to keep, or None.

    Order: the executor's recorded stop for this position, then a stop that is not a copy of
    the current episode's unknown sends (it was confirmed earlier), then the first one. A stop
    of a retired episode (an earlier position) is never chosen.
    """
    valid = [
        o
        for o in rows
        if _order_id(o) != exclude
        and (_row_shape(o) or (0, 0.0))[0] == quantity
        and not _is_retired_copy(key, o)
    ]
    if not valid:
        return None
    recorded_owner, recorded = _EPISODE_STOP.get(key, ("", ""))
    if owner and recorded_owner and recorded_owner != owner:
        recorded = ""  # another position's stop: no preference
    for o in valid:
        if recorded and _order_id(o) == recorded:
            return o
    for o in valid:
        if not _is_episode_copy(key, o):
            return o
    return valid[0]


def _note_adopted_level(order_id: str, row: dict, trigger_price: float) -> None:
    shape = _row_shape(row)
    if shape is None or _trigger_matches(shape[1], trigger_price):
        return
    if len(_ADOPTED_LEVEL) >= _ADOPTED_LEVEL_MAX:
        _ADOPTED_LEVEL.pop(next(iter(_ADOPTED_LEVEL)))
    _ADOPTED_LEVEL[order_id] = shape[1]


def _expire_stray_watch() -> None:
    now = time.monotonic()
    for key in list(_STRAY_WATCH):
        kept = [w for w in _STRAY_WATCH[key] if now - w.retired_at <= _STRAY_WATCH_TTL_S]
        if kept:
            _STRAY_WATCH[key] = kept
        else:
            del _STRAY_WATCH[key]
            _reset_stray_alert(key)


def _reset_stray_alert(key) -> None:
    """After an escalation, start counting again so a later problem on this key is escalated too.

    Called when the key's stray watch is gone or a new episode is retired onto it. A key that
    was never escalated keeps its count.
    """
    if key in _STRAY_ALERTED:
        _STRAY_ALERTED.discard(key)
        _STRAY_FAILURES.pop(key, None)


def retire_episode(key, owner: str, reason: str) -> bool:
    """Stop waiting for an in-flight stop of a position that is closed or replaced.

    Only an episode with an in-flight refusal stamp (sandbox) and a recorded owner equal to
    `owner` is retired; anything else (empty owner, plain timeout, another owner) is left exactly
    as it is. The episode moves to the stray watch, so a copy that lands later is found and
    cancelled, and the key's hold ends at once. Returns True when an episode was retired.
    """
    if owner and _EPISODE_STOP.get(key, ("", ""))[0] == owner:
        _EPISODE_STOP.pop(key, None)  # that position no longer needs its stop protected
    if not owner or _EPISODE_OWNER.get(key) != owner or key not in _INFLIGHT_SEEN:
        return False
    info = _EPISODE_SHAPES.get(key) or _EpisodeShape("", "", [])
    shapes = tuple(info.shapes)
    quantity, trigger = shapes[0] if shapes else (0, 0.0)
    now = time.monotonic()
    retired = RetiredEpisode(
        owner=owner,
        start=_EPISODE_START.get(key) or datetime.now(IST).replace(microsecond=0),
        quantity=quantity,
        trigger=trigger,
        inflight_since=_INFLIGHT_SEEN[key],
        retired_at=now,
        exchange=info.exchange,
        product=info.product,
        shapes=shapes,
    )
    _expire_stray_watch()
    watch = _STRAY_WATCH.setdefault(key, [])
    watch.append(retired)
    del watch[:-_STRAY_WATCH_MAX]
    _reset_stray_alert(key)
    _UNCONFIRMED_SL.discard(key)
    _SCAN_BEFORE_CLEAR.discard(key)
    _EPISODE_START.pop(key, None)
    _LAST_UNKNOWN_SEND.pop(key, None)
    _INFLIGHT_SEEN.pop(key, None)
    _EPISODE_OWNER.pop(key, None)
    _EPISODE_SHAPES.pop(key, None)
    _PENDING_DUPLICATE_STOPS.reset_keep(key)
    strategy, symbol, _action = key
    logger.warning(
        f"Stop for {symbol} [{strategy}] placed for entry {owner} is still being placed ({reason}); "
        "no longer waiting for it. If it lands later it is checked and cancelled."
    )
    return True


def _inherit_episode(key, retired: RetiredEpisode, owner: str, order: Order) -> None:
    """A new position needs a stop of exactly the retired episode's shape, and the core refused
    it because the old copy is still being placed. Hold with the OLD episode's start and
    in-flight stamp, so the hold ends with the core's own 300 s marker, not 300 s from now."""
    _UNCONFIRMED_SL.add(key)
    _EPISODE_START[key] = retired.start
    _INFLIGHT_SEEN[key] = retired.inflight_since
    _LAST_UNKNOWN_SEND[key] = time.monotonic()
    _EPISODE_OWNER[key] = owner
    _EPISODE_SHAPES.pop(key, None)
    _note_episode(key, owner, order)
    _PENDING_DUPLICATE_STOPS.add(key, "")
    _PENDING_DUPLICATE_STOPS.reset_keep(key)


def _matching_retired(key, owner: str, quantity: int, trigger: float) -> RetiredEpisode | None:
    """The newest unsettled retired episode of another owner that sent exactly this stop."""
    if not owner or key not in _STRAY_WATCH:
        return None
    _expire_stray_watch()
    for w in reversed(_STRAY_WATCH.get(key, [])):
        if w.settled or w.owner == owner:
            continue
        if any(q == int(quantity) and _trigger_matches(t, trigger) for q, t in w.shapes):
            return w
    return None


def _row_after(row: dict, start: datetime) -> bool:
    from signal_engine.engine.order_reconcile import parse_broker_stamp

    stamp = parse_broker_stamp(row.get("timestamp") or row.get("order_timestamp"))
    return stamp is not None and (start - stamp).total_seconds() <= _STAMP_SKEW_S


def _row_matches_retired(row: dict, retired: RetiredEpisode) -> bool:
    """Same quantity and trigger (one tick) as a send of `retired`, created after it started."""
    try:
        qty = int(row.get("quantity", 0))
        trig = float(row.get("trigger_price", 0) or 0)
    except (TypeError, ValueError):
        return False
    shaped = any(q == qty and _trigger_matches(trig, t) for q, t in retired.shapes)
    return shaped and _row_after(row, retired.start)


def _carry_over_source(
    key, order_id: str, new_owner: str, tracked_stop_ids, book, quantity=None, trigger=None
) -> RetiredEpisode | None:
    if not new_owner or not order_id or order_id in set(tracked_stop_ids or ()):
        return None
    if _EPISODE_STOP.get(key, ("", ""))[1] == order_id:
        return None  # a recorded stop: another position's, or this one's own (not a carry-over)
    row = next((o for o in book or [] if isinstance(o, dict) and _order_id(o) == order_id), None)
    if row is None:
        return None
    strategy, symbol, action = key
    if (
        str(row.get("symbol", "")).upper() != symbol
        or str(row.get("action", "")).upper() != action
        or str(row.get("strategy", "")).upper() != strategy
    ):
        return None
    status = _order_status(row)
    if status not in _LIVE_ORDER_STATUSES and status != "complete":
        return None
    try:
        qty = int(row.get("quantity", 0))
        trig = float(row.get("trigger_price", 0) or 0)
    except (TypeError, ValueError):
        return None
    if quantity is not None and qty != int(quantity):
        return None
    if trigger is not None and not _trigger_matches(trig, float(trigger)):
        return None
    _expire_stray_watch()
    for w in reversed(_STRAY_WATCH.get(key, [])):
        if not w.settled and w.owner != new_owner and _row_matches_retired(row, w):
            return w
    return None


def may_adopt_across_owner(
    key, order_id: str, new_owner: str, tracked_stop_ids, book, quantity=None, trigger=None
) -> bool:
    """May the stop `order_id`, sent for a retired episode of this key, protect `new_owner`?

    Pure check against one book read: the row is this strategy's stop on this symbol and side,
    live (or filled), with the required quantity and trigger (within one tick), created after the
    retired episode started; it is no tracked stop and no other position's recorded stop.
    """
    return (
        _carry_over_source(key, order_id, new_owner, tracked_stop_ids, book, quantity, trigger)
        is not None
    )


def adoption_audit() -> list[AdoptionRecord]:
    """Stops carried over from one entry to another, oldest first (bounded)."""
    return list(_ADOPTION_AUDIT)


def _record_carry_over(
    key, order_id: str, retired: RetiredEpisode, owner: str, quantity, trigger
) -> None:
    """Audit an explicit carry-over: log it and flag the new entry as a data-quality issue."""
    retired.settled = True
    _ADOPTION_AUDIT.append(
        AdoptionRecord(
            order_id, retired.owner, owner, int(quantity), float(trigger), datetime.now(IST)
        )
    )
    del _ADOPTION_AUDIT[:-_ADOPTION_AUDIT_MAX]
    strategy, symbol, action = key
    logger.warning(
        f"STOP CARRIED OVER | {symbol} [{strategy}]: stop {order_id} placed for entry {retired.owner} "
        f"now protects entry {owner} ({action} {quantity} @ {trigger})"
    )
    reason = (
        f"stop {order_id} placed for entry {retired.owner} was carried over to protect this entry"
    )
    try:
        from signal_engine.engine import db

        db.flag_data_quality(owner, db.DATA_QUALITY_EXECUTION_ISSUE, reason)
    except Exception:  # noqa: BLE001 - bookkeeping must never break the stop path
        logger.exception(
            f"Could not flag entry {owner} for {symbol} [{strategy}] as an execution issue"
        )


def stray_watch_keys() -> dict:
    """Keys with a retired episode still watched: {key: (exchange, product)}."""
    _expire_stray_watch()
    return {
        key: (watch[-1].exchange, watch[-1].product)
        for key, watch in _STRAY_WATCH.items()
        if any(not w.settled for w in watch)
    }


def round_to_tick(price: float, direction: str = "nearest") -> float:
    """Round price to a valid NSE tick.

    NSE ticks are tiered by price (0.01 / 0.05 / 0.10 / 0.50 / 1.00 / 5.00, NSE/CMTR/67133) and
    the tier comes from the PREVIOUS month's last close, which is not known here. The price is
    rounded to the coarsest tick that could apply (features.instruments.safe_tick), which is also
    valid under every finer tier. A fixed 0.05 was wrong above Rs 1,000: TCS 2079.75 is not a
    multiple of 0.10.

    direction: 'nearest', 'down', or 'up'
    """
    tick = safe_tick(price)
    steps = price / tick
    if direction == "down":
        n = math.floor(steps + _TICK_EPS)
    elif direction == "up":
        n = math.ceil(steps - _TICK_EPS)
    else:
        n = math.floor(steps + 0.5 + _TICK_EPS)
    return round(n * tick, 2)


def _trigger_matches(order_trigger: float, wanted: float) -> bool:
    """True when a resting order's trigger is within one tick of the wanted trigger price."""
    return abs(order_trigger - wanted) <= safe_tick(wanted) + _TICK_EPS


def build_order(
    signal: Signal,
    quantity: int,
    order_type: str = "",
    exchange: str = "",
    product: str = "",
) -> Order:
    """Convert a Signal + quantity into an Order ready for OpenAlgo."""
    action = Action.BUY if signal.direction == Direction.LONG else Action.SELL
    otype = order_type or settings.order_type
    price = 0.0 if otype == "MARKET" else signal.entry

    return Order(
        symbol=signal.symbol,
        exchange=exchange or signal.exchange or settings.exchange,
        action=action,
        quantity=quantity,
        price=price,
        order_type=otype,
        product=product or signal.product or resolved_product(settings, signal.strategy),
        strategy_tag=signal.strategy,
    )


_OUTCOME_UNKNOWN = "the server did not confirm whether the order was placed"
_NOT_SENT_MESSAGE = "could not reach OpenAlgo, so the order was not sent"


#: The only exchange and products the order sender accepts: exactly NSE+MIS and NSE+CNC.
#: Hard-coded on purpose: not configurable.
ALLOWED_ORDER_EXCHANGE = "NSE"
ALLOWED_ORDER_PRODUCTS = ("MIS", "CNC")

# (SYMBOL, EXCHANGE) of every broker row the startup restore declined to track (unknown
# product, product mismatch, ambiguous or unattributed). In-memory only: it is rebuilt by each
# startup reconcile run and is empty until one has run. main._recover_position_from_broker
# refuses to rebuild a position for any identity listed here.
UNRESOLVED_BROKER_IDENTITIES: set = set()

# The subset of the registry that the startup reconcile put there for a real broker row. A held
# entry's release must not remove these keys (main._release_entry_hold).
UNRESOLVED_STARTUP_KEYS: set = set()

# Keys of manual exposure: an operator confirmed a fill on a held entry. No later hold release may
# drop them; the startup positionbook rebuild decides (cleared with the registry at startup).
UNRESOLVED_MANUAL_KEYS: set = set()

# True once a startup run has read and validated a positionbook (a genuinely empty list counts)
# and rebuilt the registry above from it. False initially, and it stays False while no run has
# had a good book (fetch failed, malformed data, exception, early return). A LATER bad book
# keeps the previous value on purpose: the registry then still holds the last good run, so a
# transient read failure must not turn a good state false. main._recover_position_from_broker
# refuses every untracked exit while this is False.
UNRESOLVED_REGISTRY_READY: bool = False


def unresolved_identity_key(symbol, exchange) -> tuple:
    """Key of an unresolved broker row: symbol and exchange upper-case (configured exchange if none)."""
    return (str(symbol or "").upper(), str(exchange or settings.exchange or "").upper())

#: The one product the MIS end-of-day (time exit) closes. CNC is valid for the sender but is
#: never closed by the generic end of day.
MIS_EOD_PRODUCT = "MIS"


_UNKNOWN_PRODUCT_ALERTED: set[tuple] = set()


def log_unknown_product_once(pos, action: str) -> None:
    """CRITICAL, once per position, for a tracked position whose product is unknown ('').

    An unknown product is never treated as MIS: nothing is cancelled, closed or placed for the
    leg, and the leg is never read as flat. The line carries the evidence the engine has.
    """
    key = (getattr(pos, "strategy", ""), getattr(pos, "symbol", ""), getattr(pos, "entry_order_id", ""))
    if key in _UNKNOWN_PRODUCT_ALERTED:
        return
    _UNKNOWN_PRODUCT_ALERTED.add(key)
    logger.critical(
        f"PRODUCT UNKNOWN (not confirmed MIS): {pos.symbol} [{pos.strategy}] "
        f"exchange={getattr(pos, 'exchange', '')!r} qty={getattr(pos, 'quantity', '?')} "
        f"entry_order_id={getattr(pos, 'entry_order_id', '')!r} "
        f"sl_order_id={getattr(pos, 'sl_order_id', '')!r}: {action} not attempted, no order "
        "is cancelled, placed or sent for it and it is not treated as closed; close it by hand"
    )


def route_refusal(exchange, product) -> str | None:
    """Return a short ASCII reason when (exchange, product) may not be sent, else None.

    This is an exchange + product guard and nothing more: exactly two combinations pass, NSE+MIS
    and NSE+CNC. Both values must be str and EXACTLY equal (case-sensitive, no strip, no
    upper-casing). It does NOT distinguish equity from ETF or special series, and it makes no
    instrument-type check. None, empty, blank, ' NSE', 'nse', 'BSE', 'cnc', 'NRML' and non-str
    values are all refused.
    """
    if (
        isinstance(exchange, str) and exchange == ALLOWED_ORDER_EXCHANGE
        and isinstance(product, str) and product in ALLOWED_ORDER_PRODUCTS
    ):
        return None
    return (
        f"only {ALLOWED_ORDER_EXCHANGE} exchange + {' or '.join(ALLOWED_ORDER_PRODUCTS)} product "
        f"is allowed (exchange={exchange!r}, product={product!r})"
    )


def is_mis_eod_leg(exchange, product) -> bool:
    """True only for an exact NSE+MIS leg: the only legs the MIS end-of-day close handles.

    NSE+CNC (valid for the sender) and any leg the sender would refuse are both "kept" by the
    time exit: never closed, none of their orders cancelled. Pure, exact match, no normalising.
    """
    return (
        isinstance(exchange, str) and exchange == ALLOWED_ORDER_EXCHANGE
        and isinstance(product, str) and product == MIS_EOD_PRODUCT
    )


def validate_order_scope_config(broker_exchange, broker_product, profile_products) -> None:
    """Fail-fast startup check that the configuration can only ever produce NSE+MIS or NSE+CNC orders.

    broker_exchange must equal the allowed exchange exactly and broker_product must be one of the
    allowed products; every value in profile_products (a mapping of profile name -> product, or
    an iterable of (name, product)) must be empty or one of the allowed products. Raises
    ValueError naming the key and value.
    """
    allowed = " or ".join(repr(p) for p in ALLOWED_ORDER_PRODUCTS)
    if not isinstance(broker_exchange, str) or broker_exchange != ALLOWED_ORDER_EXCHANGE:
        raise ValueError(
            f"invalid config: broker.exchange={broker_exchange!r}; only "
            f"{ALLOWED_ORDER_EXCHANGE!r} is allowed (NSE+MIS and NSE+CNC order guard)"
        )
    if not isinstance(broker_product, str) or broker_product not in ALLOWED_ORDER_PRODUCTS:
        raise ValueError(
            f"invalid config: broker.product={broker_product!r}; only {allowed} is allowed "
            "(NSE+MIS and NSE+CNC order guard)"
        )
    items = profile_products.items() if hasattr(profile_products, "items") else profile_products
    for name, product in items:
        if product is None or product == "":
            continue
        if not isinstance(product, str) or product not in ALLOWED_ORDER_PRODUCTS:
            raise ValueError(
                f"invalid config: strategy_profiles.{name}.product={product!r}; only empty or "
                f"{allowed} is allowed (NSE+MIS and NSE+CNC order guard)"
            )


async def send_order(order: Order) -> TradeResult:
    """Send order to OpenAlgo REST API asynchronously.

    Final enforcement of the NSE+MIS / NSE+CNC guard: anything else is refused before a payload
    is built or an HTTP client is created.
    """
    refusal = route_refusal(order.exchange, order.product)
    if refusal is not None:
        message = f"order blocked: {refusal}"
        logger.error(f"{message} symbol={order.symbol!r} strategy={order.strategy_tag!r}")
        return TradeResult(status=OrderStatus.REJECTED, message=message)
    url = f"{settings.openalgo_base_url}/api/v1/placeorder"
    payload = _placeorder_payload(order)

    # `reply_received` separates "the request may have reached the server" from "it never left":
    # an exception after the reply came back (bad JSON, an unreadable body) leaves the order's
    # outcome unknown, exactly like a read timeout.
    reply_received = False
    try:
        async with httpx.AsyncClient(timeout=settings.order_timeout) as client:
            response = await client.post(url, json=payload)
            reply_received = True
            data = (
                response.json()
                if response.headers.get("content-type", "").startswith("application/json")
                else {}
            )
            return _interpret_placeorder(order, response, data)
    except httpx.TimeoutException:
        logger.error(f"Timeout sending order for {order.symbol}")
        return TradeResult(status=OrderStatus.TIMEOUT, message="Request timed out")
    except httpx.ConnectError as e:
        # The connection was never made, so the order was never sent: a definite failure.
        logger.error(f"Error sending order for {order.symbol}: {e}")
        return TradeResult(status=OrderStatus.ERROR, message=_NOT_SENT_MESSAGE)
    except httpx.TransportError as e:
        # ReadError, WriteError, RemoteProtocolError ...: the request may have been sent.
        logger.error(f"Transport error sending order for {order.symbol}: {e!r}")
        return TradeResult(status=OrderStatus.TIMEOUT, message=_OUTCOME_UNKNOWN)
    except Exception as e:
        logger.error(f"Error sending order for {order.symbol}: {e}")
        if reply_received:
            return TradeResult(status=OrderStatus.TIMEOUT, message=_OUTCOME_UNKNOWN)
        return TradeResult(status=OrderStatus.ERROR, message=_NOT_SENT_MESSAGE)


def _placeorder_payload(order: Order) -> dict:
    """Map an Order onto the OpenAlgo placeorder request body."""
    payload = {
        "apikey": settings.openalgo_api_key,
        "strategy": order.strategy_tag,
        "symbol": order.symbol,
        "action": order.action.value,
        "exchange": order.exchange,
        "pricetype": order.order_type,
        "product": order.product,
        "quantity": order.quantity,
        "price": order.price,
    }
    if order.trigger_price > 0:
        payload["trigger_price"] = order.trigger_price
    return payload


def _interpret_placeorder(order: Order, response, data: dict) -> TradeResult:
    """Turn a placeorder response into a TradeResult.

    Deliberately avoids raise_for_status so the JSON error message survives, and
    treats a success status with a null orderid as a rejection — some brokers answer
    that way when the order was refused downstream.
    """
    if response.status_code >= 500:
        # OpenAlgo core answers 500 when its broker call raised, which can happen after the
        # broker accepted the order. The outcome is unknown, so it is handled like a timeout
        # (reconciled against the order book, never resent blindly).
        reason = data.get("message", response.text)
        logger.warning(f"Order outcome unknown for {order.symbol}: server error: {reason}")
        # The server's own message is written for users; a raw body or a status code is not.
        server_message = data.get("message")
        return TradeResult(
            status=OrderStatus.TIMEOUT,
            message=server_message if isinstance(server_message, str) and server_message
            else _OUTCOME_UNKNOWN,
        )

    if response.status_code >= 400:
        reason = data.get("message", response.text)
        mode = data.get("mode", "")
        mode_tag = f" [{mode}]" if mode else ""
        logger.warning(f"Order rejected for {order.symbol}{mode_tag}: {reason}")
        # Only the core's own flag counts. A bare 409 is also the position-lock-busy answer (a
        # DIFFERENT order holds the position, nothing was placed); that is an ordinary rejection.
        inflight = data.get("inflight") is True
        return TradeResult(status=OrderStatus.REJECTED, message=reason, inflight=inflight)

    if data.get("status") == "error":
        reason = data.get("message", "Unknown error")
        logger.warning(f"Order failed for {order.symbol}: {reason}")
        return TradeResult(status=OrderStatus.REJECTED, message=reason)

    raw_order_id = data.get("orderid")
    if raw_order_id is None:
        reason = data.get("message", "Order returned success but no order ID")
        logger.warning(f"Order rejected for {order.symbol}: {reason}")
        return TradeResult(status=OrderStatus.REJECTED, message=reason)

    return TradeResult(
        order_id=str(raw_order_id),
        status=OrderStatus.SUCCESS,
        message=str(data.get("status", "")),
    )


def build_exit_order(
    symbol: str,
    exchange: str,
    quantity: int,
    product: str,
    strategy_tag: str,
    direction: "Direction" = None,
) -> Order:
    """Build a MARKET order to close an existing position.

    For LONG positions: SELL to close.
    For SHORT positions: BUY to cover.
    """
    from signal_engine.engine.models import Direction as _Direction

    if direction is None:
        direction = _Direction.LONG
    action = Action.SELL if direction == _Direction.LONG else Action.BUY
    return Order(
        symbol=symbol,
        exchange=exchange,
        action=action,
        quantity=quantity,
        price=0.0,
        order_type="MARKET",
        product=product,
        strategy_tag=strategy_tag,
    )


async def place_sl_order(
    symbol: str,
    exchange: str,
    direction: "Direction",
    quantity: int,
    sl_price: float,
    product: str,
    strategy_tag: str,
    owner: str = "",
    reconcile: bool = False,
) -> TradeResult:
    """Place a SL-M order with retries. Reusable for initial bracket and re-placement after partial exit.

    For LONG positions: SELL SL-M with trigger at sl_price (rounded up — fires earlier).
    For SHORT positions: BUY SL-M with trigger at sl_price (rounded down — fires earlier).

    `owner` is the entry order id of the position the stop protects. "" keeps the old behaviour.
    A non-empty owner that differs from the owner of an in-flight episode (sandbox) retires that
    episode instead of waiting for it (see retire_episode).

    `reconcile=True` (a stop for a position that is already open, whose earlier submission may
    still land) applies the BUG-059 quantity guard, in the sandbox only (sandbox_stop_rules): the
    order book is read before any send, and a live stop of this strategy, symbol and side means
    nothing is sent. A stop of the position's quantity is adopted instead, even at another level
    (adopted_stop_level tells the caller its level); any other live stop holds the send. It never
    cancels anything. On a live broker the flag changes nothing.

    Returns TradeResult — caller must check .status == OrderStatus.SUCCESS.
    """
    from signal_engine.engine.models import Direction as _Direction

    action = Action.SELL if direction == _Direction.LONG else Action.BUY
    # Conservative rounding: trigger SL before the stated price to minimise loss
    # LONG SL is below entry — round UP so trigger fires before reaching stated price
    # SHORT SL is above entry — round DOWN so trigger fires before reaching stated price
    sl_direction = "up" if direction == _Direction.LONG else "down"
    trigger_price = round_to_tick(sl_price, sl_direction)

    sl_order = Order(
        symbol=symbol,
        exchange=exchange,
        action=action,
        quantity=quantity,
        price=0.0,
        order_type=settings.bracket_sl_order_type,
        product=product,
        strategy_tag=strategy_tag,
        trigger_price=trigger_price,
    )

    key = (strategy_tag.upper(), symbol.upper(), action.value)
    owner = owner if isinstance(owner, str) else ""
    call_started = datetime.now(IST).replace(microsecond=0)  # broker order stamps are whole seconds
    # One submission per strategy/symbol/side at a time: a second caller (the tracker's missing-stop
    # retry) must see what the first one left on the book, not race it.
    async with _stop_lock(key):
        return await _place_sl_order_locked(
            sl_order,
            trigger_price,
            symbol,
            strategy_tag,
            action,
            key,
            call_started,
            owner,
            reconcile,
        )


async def _place_sl_order_locked(
    sl_order: Order,
    trigger_price: float,
    symbol: str,
    strategy_tag: str,
    action: Action,
    key,
    call_started: datetime,
    owner: str = "",
    reconcile: bool = False,
) -> TradeResult:
    renewed = False  # this call retired another position's in-flight episode or met its copy
    if owner:
        prior = _EPISODE_OWNER.get(key, "")
        if prior and prior != owner and key in _INFLIGHT_SEEN:
            # BUG-042 re-entry: the in-flight stop belongs to an earlier position. Waiting for it
            # would leave this position without a stop for up to 300 s.
            renewed = retire_episode(key, prior, f"a new entry {owner} needs its own stop")
        retired = _matching_retired(key, owner, sl_order.quantity, trigger_price)
        if retired is not None:
            # Exactly the old stop's shape: the core refuses this send while the old copy is in
            # flight, and a copy that has landed is that same order. Look for it first.
            renewed = True
            _COLLISION[key] = (owner, retired)
            if key not in _UNCONFIRMED_SL:
                found, readable = await _scan_resting_sl_order(
                    sl_order, trigger_price, since=retired.start
                )
                if not readable:
                    _inherit_episode(key, retired, owner, sl_order)
                    logger.error(
                        f"SL for {symbol}: an earlier entry's stop of the same size may still land and "
                        "the order book is unreadable - not sending"
                    )
                    return TradeResult(
                        status=OrderStatus.TIMEOUT,
                        message="earlier SL submission unconfirmed; order book unreadable",
                    )
                if found is not None:
                    adopted = await _adopt_carried_over(
                        key, found, owner, sl_order, trigger_price, symbol, strategy_tag, action
                    )
                    if adopted is not None:
                        return adopted
    # BUG-059 quantity guard, sandbox only: one order-book read, reused by the scan below.
    guard = reconcile and sandbox_stop_rules()
    guard_book = None
    if guard:
        from signal_engine.engine import api_client

        guard_book = await api_client.fetch_orderbook()

    async def _guard_read():
        return guard_book

    if key in _UNCONFIRMED_SL:
        # An earlier submission for this stop timed out and was never resolved. It may have
        # landed (or even fired) since: adopt it, and send nothing without proof.
        found, readable = await _scan_resting_sl_order(
            sl_order,
            trigger_price,
            _guard_read if guard else None,
            since=_EPISODE_START.get(key, call_started),
        )
        collision = _COLLISION.get(key)
        if found is not None and owner and collision is not None and collision[0] == owner:
            adopted = await _adopt_carried_over(
                key, found, owner, sl_order, trigger_price, symbol, strategy_tag, action
            )
            if adopted is not None:
                return adopted
            found = None  # not provably the old position's copy: never adopted across entries
        if found is not None and guard and "already triggered" not in found.message:
            kept = await _keep_working_stop(
                key,
                guard_book,
                found.order_id,
                sl_order,
                trigger_price,
                symbol,
                strategy_tag,
                action,
                owner,
            )
            if kept is not None:
                return kept
        if found is not None:
            logger.info(
                f"SL for {symbol} adopted from an earlier unconfirmed submission: id={found.order_id}"
            )
            # Several submissions can land together (LICI 2026-10-15: five): keep one, remove the
            # rest. The unconfirmed flag stays until a book read proves the cleanup (see
            # _reconcile_pending_key), not merely because a cancel request was sent.
            await _remove_duplicate_stops(symbol, strategy_tag, action.value, found.order_id)
            _end_episode(key)
            if owner:
                _EPISODE_STOP[key] = (owner, found.order_id)
            return found
        recent_unknown = time.monotonic() - _LAST_UNKNOWN_SEND.get(key, float("-inf")) < _RESEND_GRACE_S
        inflight_held = (
            time.monotonic() - _INFLIGHT_SEEN.get(key, float("-inf")) < _INFLIGHT_HOLD_S
        )
        if guard and readable and guard_book is not None:
            held = _guard_live_stops(
                key, guard_book, sl_order, trigger_price, symbol, strategy_tag, action, owner
            )
            if held is not None:
                return held
        if readable and (recent_unknown or inflight_held):
            # Reconciled just now: nothing is on the book, but the last submission's outcome is
            # still unknown and it may yet land. Sending again is the duplicate-stop path.
            logger.warning(
                f"SL for {symbol}: an earlier submission has not appeared on the order book yet; "
                "holding, the position stays under watch"
                + ("; it is still being placed" if inflight_held else "")
            )
            return TradeResult(status=OrderStatus.TIMEOUT, message=HOLD_MESSAGE)
        if not readable:
            logger.error(
                f"SL for {symbol}: earlier submission unconfirmed and the order book is "
                "unreadable - not re-sending"
            )
            return TradeResult(
                status=OrderStatus.TIMEOUT,
                message="earlier SL submission unconfirmed; order book unreadable",
            )
    elif guard and guard_book is not None:
        # Confirmed key: nothing of ours is in flight, but a stop may already be working (a cancel
        # that did not take, an untracked copy). An unreadable book sends, as before.
        held = _guard_live_stops(
            key, guard_book, sl_order, trigger_price, symbol, strategy_tag, action, owner
        )
        if held is not None:
            return held

    ambiguous = key in _UNCONFIRMED_SL
    result: TradeResult = TradeResult(status=OrderStatus.ERROR, message="Not attempted")
    attempts_made = 0
    unknown_sends = 0
    for attempt in range(1, settings.bracket_max_sl_retries + 1):
        attempts_made = attempt
        result = await send_order(sl_order)
        if result.status == OrderStatus.SUCCESS:
            logger.info(
                f"SL placed for {symbol}: id={result.order_id} trigger={trigger_price} (attempt {attempt})"
            )
            break
        inflight_refused = is_inflight_rejection(result)
        if not inflight_refused:
            logger.warning(
                f"SL attempt {attempt}/{settings.bracket_max_sl_retries} failed for {symbol}: {result.message}"
            )
        if inflight_refused:
            # The core refused this send: an identical stop is still being placed by an earlier
            # request. That is the same unknown as a timeout, so flag the key, send nothing more
            # this cycle and report HOLD_MESSAGE (the tracker's retry does not count it).
            # Residual gap (BUG-042): if the earlier request never lands the position stays
            # without a stop for up to _INFLIGHT_HOLD_S from the first refusal (about 30 s
            # before this change). A placement slower than that can still be duplicated; the
            # 120 s twin audit is the backstop. A restart forgets the hold (R5 is not
            # implemented), so the first retry after a restart sends.
            # Re-entry (BUG-042, sandbox only): the hold belongs to the position that sent the
            # stop (owner = its entry order id). A new position with another owner retires the
            # old episode at the top of this function and sends its own stop at once.
            # KNOWN EXPOSURE (bounded, not removed):
            # (a) a new stop of exactly the old shape is refused by the core while the old copy
            #     is in flight, so the new position has no stop for up to 300 s from the OLD
            #     episode's first refusal (the core's own marker). If the old copy lands it is
            #     carried over with an audit log line and a data-quality flag; if it never lands
            #     the hold ends with the marker and the stop is sent.
            # (b) an empty owner (a legacy caller, a restored position with no entry id) keeps
            #     the old per-key hold exactly.
            # (c) a plain timeout (no in-flight refusal, live brokers) is never retired, so the
            #     in-flight hold is unchanged for live brokers. The duplicate cleanup's preference
            #     for the executor's recorded stop over the first stop in the book does apply to
            #     them: the recorded id is the tracked stop, so it is the one to keep. With twin
            #     stops on a live broker only the choice of which twin is kept changes.
            # (d) the episode state and the stray watch are in memory: after a restart nothing
            #     is retired or watched. The 120 s twin audit finds a late old stop only when it
            #     is an exact twin of the live stops; one of another size is not alerted.
            # (e) the stray watch keeps at most 4 episodes per key for 1800 s; a copy landing
            #     later is not cancelled by it.
            # (f) a stray stop is cancelled only when it matches a retired episode's shape; a
            #     cancel that fills is reported CRITICAL and no automatic order is placed.
            collision = _COLLISION.get(key)
            if (
                owner
                and collision is not None
                and collision[0] == owner
                and time.monotonic() - collision[1].inflight_since < _INFLIGHT_HOLD_S
            ):
                # The refused copy is the retired episode's own order: inherit its start and
                # stamp, so this hold ends with the core's marker, not 300 s from now.
                _inherit_episode(key, collision[1], owner, sl_order)
                logger.warning(
                    f"Stop for {symbol} is the same order an earlier entry's stop is still placing; "
                    "waiting for it and taking it over when it lands"
                )
                return TradeResult(status=OrderStatus.TIMEOUT, message=HOLD_MESSAGE)
            _UNCONFIRMED_SL.add(key)
            _EPISODE_START.setdefault(key, call_started)
            _note_episode(key, owner, sl_order)
            now = time.monotonic()
            seen = _INFLIGHT_SEEN.get(key)
            if seen is None or now - seen >= _INFLIGHT_HOLD_S:
                _INFLIGHT_SEEN[key] = now  # first refusal of this episode; an expired stamp restarts
            _LAST_UNKNOWN_SEND[key] = time.monotonic()
            _PENDING_DUPLICATE_STOPS.add(key, "")
            # A kept id from an earlier episode names a stop that is not this one: left in place
            # it bypasses the resolver's lone-stop deferral and lets the retry send a twin. The
            # forgotten id is kept as prior_keep: if twins are live, the resolver keeps it rather
            # than the first stop in the book, so a tracked stop is never the one cancelled.
            _PENDING_DUPLICATE_STOPS.reset_keep(key)
            logger.warning(
                f"Stop for {symbol} is still being placed by an earlier request; waiting for it"
            )
            return TradeResult(status=OrderStatus.TIMEOUT, message=HOLD_MESSAGE)
        if result.status == OrderStatus.TIMEOUT:
            # A client-side TIMEOUT does not mean the broker never got the order — only
            # that the response never arrived in time. Blindly retrying stacks duplicate
            # LIVE SL-M orders on top of one that actually went through. Confirmed
            # 2026-09-24: 5 consecutive "failed" SL retries each for NAUKRI and SOLARINDS
            # had ALL actually succeeded on the broker — every attempt reported TIMEOUT,
            # yet the orderbook showed 5 resting SL-M orders per symbol. Check before
            # retrying (or giving up) so a genuine broker fill is adopted, not duplicated.
            ambiguous = True
            _UNCONFIRMED_SL.add(key)
            _EPISODE_START.setdefault(key, call_started)
            _note_episode(key, owner, sl_order)
            recovered, readable = await _await_resting_sl_order(
                sl_order, trigger_price, since=_EPISODE_START[key]
            )
            if recovered is not None:
                result = recovered
                logger.info(
                    f"SL for {symbol} confirmed on the broker despite client timeout: "
                    f"id={recovered.order_id} (attempt {attempt})"
                )
                break
            if not readable:
                # No proof either way, and a timeout is not a rejection: a retry could stack
                # a second live stop. The key stays flagged, so the next call reconciles first.
                logger.error(
                    f"SL attempt {attempt} for {symbol} unconfirmed and the order book is "
                    "unreadable - not retrying"
                )
                break
            _LAST_UNKNOWN_SEND[key] = time.monotonic()
            unknown_sends += 1
            if unknown_sends >= _MAX_UNKNOWN_SENDS:
                logger.error(
                    f"SL for {symbol}: {unknown_sends} submissions have an unknown outcome and none is on "
                    "the book - no further send this cycle; the next cycle reconciles first"
                )
                break
        if attempt < settings.bracket_max_sl_retries:
            await asyncio.sleep(settings.bracket_retry_delay)

    if result.status != OrderStatus.SUCCESS:
        # An in-flight refusal never reaches here: it returns at the hold above.
        logger.error(f"SL failed after {attempts_made} attempts for {symbol} — no SL protection")
        if ambiguous:
            # Timed-out requests can still land: INFY 2026-10-15 ended with nine live stops after
            # "no SL protection" was logged. Keep watching this key until the book is settled.
            _PENDING_DUPLICATE_STOPS.add(key, "")
    else:
        if ambiguous:
            # An earlier timed-out request can land after the retry that replaced it (HINDALCO
            # 2026-10-14, 6 ms apart). Keep the confirmed order, cancel any twin. The unconfirmed
            # flag is cleared only when a book read proves no twin is left.
            await _remove_duplicate_stops(symbol, strategy_tag, action.value, result.order_id)
        elif (renewed or (owner and key in _STRAY_WATCH)) and key in _PENDING_DUPLICATE_STOPS:
            # A retired episode left an entry: the resolver must keep THIS stop, not live[0].
            # tracker.unregister retires the episode before this call, so `renewed` is False
            # then; the stray watch shows that an earlier position's stop may still land.
            # Recorded as the kept id only with a non-empty owner and a pending duplicate
            # cleanup on the key.
            _PENDING_DUPLICATE_STOPS.add(key, result.order_id)
        _end_episode(key)
        if owner:
            _EPISODE_STOP[key] = (owner, result.order_id)

    return result


def _guard_live_stops(
    key,
    book: list,
    sl_order: Order,
    trigger_price: float,
    symbol: str,
    strategy_tag: str,
    action: Action,
    owner: str,
) -> TradeResult | None:
    """BUG-059 quantity guard (sandbox): a result instead of a send, or None when no stop of this
    strategy, symbol and side is working. Never cancels anything.

    Every caller sends the whole position, so any live stop plus a new one exceeds it. A live stop
    of the position's quantity is adopted, even at another level. Any other live stop (larger or
    smaller than the position) holds the send: a second stop would sell more than is held.
    """
    rows = protective_orders(book, symbol, strategy_tag, action.value)
    if not rows:
        return None
    keep = _valid_stop_to_keep(key, rows, sl_order.quantity, owner=owner)
    if keep is None:
        live_qty = sum((_row_shape(o) or (0, 0.0))[0] for o in rows)
        logger.error(
            f"SL for {symbol} [{strategy_tag}]: stop orders for {live_qty} shares are already working "
            f"on a {sl_order.quantity}-share position; not sending another. Check the stop orders "
            "for this symbol in the order book"
        )
        return TradeResult(status=OrderStatus.TIMEOUT, message=HOLD_MESSAGE)
    keep_id = _order_id(keep)
    level = (_row_shape(keep) or (0, trigger_price))[1]
    logger.warning(
        f"SL for {symbol} [{strategy_tag}]: stop {keep_id} for {sl_order.quantity} shares at {level} "
        f"is already working; keeping it instead of sending a new one at {trigger_price}"
    )
    _note_adopted_level(keep_id, keep, trigger_price)
    if len(rows) > 1 or key in _UNCONFIRMED_SL:
        # A surplus stop, or a copy of an unknown send that may still land: the duplicate resolver
        # keeps this stop and removes the rest through its verified sweep.
        _PENDING_DUPLICATE_STOPS.add(key, keep_id)
    if owner:
        _EPISODE_STOP[key] = (owner, keep_id)
    return TradeResult(
        order_id=keep_id, status=OrderStatus.SUCCESS, message="kept the stop already working"
    )


async def _keep_working_stop(
    key,
    book: list | None,
    copy_id: str,
    sl_order: Order,
    trigger_price: float,
    symbol: str,
    strategy_tag: str,
    action: Action,
    owner: str,
) -> TradeResult | None:
    """BUG-059 (sandbox): a late copy of this episode landed beside a stop of the position's
    quantity that was already working. Keep that stop, remove the copy through the verified sweep
    (a valid stop is never cancelled to get a tighter one). None when no such stop is live."""
    if book is None:
        return None
    rows = protective_orders(book, symbol, strategy_tag, action.value)
    keep = _valid_stop_to_keep(key, rows, sl_order.quantity, exclude=copy_id, owner=owner)
    if keep is None or _is_episode_copy(key, keep):
        return None
    keep_id = _order_id(keep)
    logger.warning(
        f"SL for {symbol} [{strategy_tag}]: stop {keep_id} already protects the position; keeping it "
        f"and removing the late copy {copy_id} so the stop quantity does not exceed the position"
    )
    _note_adopted_level(keep_id, keep, trigger_price)
    await _remove_duplicate_stops(symbol, strategy_tag, action.value, keep_id)
    _end_episode(key)
    if owner:
        _EPISODE_STOP[key] = (owner, keep_id)
    return TradeResult(
        order_id=keep_id, status=OrderStatus.SUCCESS, message="kept the stop already working"
    )


async def _adopt_carried_over(
    key,
    found: TradeResult,
    owner: str,
    sl_order: Order,
    trigger_price: float,
    symbol: str,
    strategy_tag: str,
    action: Action,
    fetch_book=None,
) -> TradeResult | None:
    """Adopt a stop an earlier position's episode sent, only when a fresh book read proves it.

    Returns the adopted stop, or None when it cannot be proved to be that copy (nothing adopted).
    """
    if fetch_book is None:
        from signal_engine.engine.api_client import fetch_orderbook as fetch_book

    book = await fetch_book()
    retired = _carry_over_source(
        key, found.order_id, owner, (), book, sl_order.quantity, trigger_price
    )
    if retired is None:
        logger.warning(
            f"SL for {symbol}: stop {found.order_id} matches but could not be proved to come from "
            "the earlier entry; it is not taken over"
        )
        return None
    _record_carry_over(key, found.order_id, retired, owner, sl_order.quantity, trigger_price)
    await _remove_duplicate_stops(symbol, strategy_tag, action.value, found.order_id)
    _end_episode(key)
    _EPISODE_STOP[key] = (owner, found.order_id)
    return found


async def adopt_resting_stop(
    symbol: str,
    exchange: str,
    direction: "Direction",
    quantity: int,
    sl_price: float,
    product: str,
    strategy_tag: str,
    fetch_book=None,
    owner: str = "",
    reconcile: bool = False,
) -> TradeResult | None:
    """Reconcile only: adopt a matching stop that landed late, send nothing.

    For a position whose submissions all ended unknown. Returns the stop (twins removed) or
    None when none is on the book or the book cannot be read. With an `owner`, a stop that an
    earlier position's retired episode sent is adopted only through the audited carry-over.
    `reconcile=True` applies the BUG-059 rules in the sandbox only (see place_sl_order): a stop
    of the position's quantity already working is kept, at its own level, over a late copy.
    """
    from signal_engine.engine.models import Direction as _Direction

    action = Action.SELL if direction == _Direction.LONG else Action.BUY
    trigger_price = round_to_tick(sl_price, "up" if direction == _Direction.LONG else "down")
    order = Order(
        symbol=symbol, exchange=exchange, action=action, quantity=quantity, price=0.0,
        order_type=settings.bracket_sl_order_type, product=product, strategy_tag=strategy_tag,
        trigger_price=trigger_price,
    )
    key = (strategy_tag.upper(), symbol.upper(), action.value)
    owner = owner if isinstance(owner, str) else ""
    guard = reconcile and sandbox_stop_rules()
    read: list = []
    if guard:
        # Keep the one book read for the BUG-059 rules below.
        inner = fetch_book
        if inner is None:
            from signal_engine.engine.api_client import fetch_orderbook as inner

        async def fetch_book():
            book = await inner()
            read.append(book)
            return book

    async with _stop_lock(key):
        found, _readable = await _scan_resting_sl_order(
            order, trigger_price, fetch_book, since=_EPISODE_START.get(key)
        )
        guard_book = read[0] if read else None
        if found is None:
            if guard and guard_book is not None:
                held = _guard_live_stops(
                    key, guard_book, order, trigger_price, symbol, strategy_tag, action, owner
                )
                if held is not None and held.status == OrderStatus.SUCCESS:
                    return held
            return None
        if _matching_retired(key, owner, quantity, trigger_price) is not None:
            return await _adopt_carried_over(
                key, found, owner, order, trigger_price, symbol, strategy_tag, action, fetch_book
            )
        if guard and "already triggered" not in found.message:
            kept = await _keep_working_stop(
                key,
                guard_book,
                found.order_id,
                order,
                trigger_price,
                symbol,
                strategy_tag,
                action,
                owner,
            )
            if kept is not None:
                return kept
        logger.info(f"SL for {symbol} adopted by reconcile-only recovery: id={found.order_id}")
        await _remove_duplicate_stops(symbol, strategy_tag, action.value, found.order_id)
        _end_episode(key)
        if owner:
            _EPISODE_STOP[key] = (owner, found.order_id)
        return found


def flag_duplicate_stop_groups(book: list, keep_ids: dict | None = None) -> list[tuple]:
    """Put every exact-twin stop group on the book on the pending list. Idempotent.

    `keep_ids` maps a key to the stop the caller tracks, which is preferred when it is one of the
    twins. Returns the keys flagged.
    """
    keep_ids = keep_ids or {}
    flagged = []
    for key, ids in find_duplicate_stop_groups(book).items():
        wanted = keep_ids.get(key, "")
        _PENDING_DUPLICATE_STOPS.add(key, wanted if wanted in ids else "")
        flagged.append(key)
    return flagged


async def _remove_duplicate_stops(symbol: str, strategy: str, action: str, keep_id: str) -> None:
    """Remove every live protective order except `keep_id`, and say only what the book proves.

    A cancel request result is not an order state (INFY 2026-10-15: all five cancel requests timed
    out). Success is claimed only for orders a fresh book read shows cancelled. Anything else is
    logged as unresolved and stays on the pending list for resolve_pending_duplicate_stops().
    """
    key = (strategy.upper(), symbol.upper(), action.upper())
    await asyncio.sleep(float(getattr(settings, "sl_timeout_settle_seconds", 3.0)))
    _PENDING_DUPLICATE_STOPS.add(key, keep_id)
    await resolve_pending_duplicate_stops(force=True, only=key)


def find_duplicate_stop_groups(book: list) -> dict[tuple, list[str]]:
    """Live protective orders that are exact twins: same strategy, symbol, side, quantity, trigger.

    Stateless, so it works after a restart. A key is reported only when ALL of its live stops are
    twins of one another, so a strategy's deliberately different stops are never touched.
    Returns {(strategy, symbol, action): [order ids]} with at least two ids each.
    """
    by_key: dict[tuple, list[dict]] = {}
    for o in book or []:
        if not isinstance(o, dict) or not _order_id(o):
            continue
        if str(o.get("pricetype") or o.get("price_type") or "").upper() not in _STOP_PRICE_TYPES:
            continue
        if _order_status(o) not in _LIVE_ORDER_STATUSES:
            continue
        key = (str(o.get("strategy", "")).upper(), str(o.get("symbol", "")).upper(),
               str(o.get("action", "")).upper())
        if not key[0]:
            continue  # an untagged row cannot be attributed to a strategy
        by_key.setdefault(key, []).append(o)
    groups: dict[tuple, list[str]] = {}
    for key, rows in by_key.items():
        if len(rows) < 2:
            continue
        sigs = {(str(r.get("quantity")), str(r.get("trigger_price"))) for r in rows}
        if len(sigs) == 1:
            groups[key] = [_order_id(r) for r in rows]
    return groups


def escalations() -> list[tuple]:
    """Pending keys that failed to settle repeatedly and have not been handed to an operator yet.

    Marks them alerted; the caller sends the alert. A key stays pending (and keeps being retried)
    after it is escalated.
    """
    out = []
    for key in _PENDING_DUPLICATE_STOPS.keys():
        entry = _PENDING_DUPLICATE_STOPS.get(key)
        if entry is not None and entry.failures >= _ESCALATE_AFTER_FAILURES and not entry.alerted:
            entry.alerted = True
            out.append(key)
    # Stray stops (resolve_stray_stops) share this hand-out: once per key until
    # _reset_stray_alert starts the count again.
    for key, failures in list(_STRAY_FAILURES.items()):
        if failures >= _ESCALATE_AFTER_FAILURES and key not in _STRAY_ALERTED and key not in out:
            _STRAY_ALERTED.add(key)
            out.append(key)
    return out


async def resolve_stray_stops(
    positions: dict, flat: set, fetch_book=None, cancel=None
) -> list[StrayAction]:
    """Find and cancel a late stop of a retired episode (or any stop on a proved-flat key).

    `positions` maps a key to the PositionStop of the tracked position on it; `flat` holds keys
    whose own position a readable position read proved zero. One order-book read, and only when
    a key is watched or flat. A stop is never targeted when it is a tracked stop, a recorded
    current stop (_EPISODE_STOP, which covers the bracket placed before tracker.register) or an
    audited carry-over. Per key:

    * open (a tracked or recorded current stop exists): a live stop matching a retired episode's
      shape (quantity, trigger within one tick, created after it started) is cancelled at once;
      any other untracked stop beside a tracked one is only escalated.
    * flat (no position, no new episode): every live stop of the key is cancelled once two
      consecutive passes have seen it.
    * neither (position state unknown): nothing is cancelled; escalated after three passes.

    A cancel is verified by a fresh read. Cancelled: done. Filled: CRITICAL, no automatic order.
    Still live or unreadable: counted; three in a row escalate once through escalations().
    A key whose stop lock is held is skipped. Each cancel runs under the key's stop lock, after
    the protected ids and the busy state are checked again. Never raises out of a bad row.
    """
    _expire_stray_watch()
    for key in list(_STRAY_SEEN):
        if key not in flat:
            _STRAY_SEEN.pop(key, None)
    if not (any(not w.settled for ws in _STRAY_WATCH.values() for w in ws) or flat):
        return []
    if fetch_book is None or cancel is None:
        from signal_engine.engine import api_client

        fetch_book = fetch_book or api_client.fetch_orderbook
        cancel = cancel or api_client.cancel_order
    book = await fetch_book()
    if book is None:
        return []  # fails closed: nothing is cancelled without a readable book
    positions = positions or {}
    protected = _protected_stop_ids(positions)
    keys = set(flat) | {k for k, ws in _STRAY_WATCH.items() if any(not w.settled for w in ws)}
    keys |= set(positions)
    actions: list[StrayAction] = []
    for key in sorted(keys):
        if _stop_lock(key).locked():
            continue  # a submission for this key is running; look again next pass
        strategy, symbol, action = key
        live = [
            o
            for o in protective_orders(book, symbol, strategy, action)
            if _order_id(o) not in protected
        ]
        watch = [w for w in _STRAY_WATCH.get(key, []) if not w.settled]
        pos = positions.get(key)
        current = (pos is not None and pos.sl_order_id) or _EPISODE_STOP.get(key, ("", ""))[1]
        busy = _stop_busy(key)
        targets: list[tuple[dict, RetiredEpisode | None]] = []
        flat_branch = key in flat and pos is None and not busy
        if flat_branch:
            seen_before = _STRAY_SEEN.get(key, set())
            matched = []
            for o in live:
                w = next((w for w in watch if _row_matches_retired(o, w)), None)
                if w is None:
                    # Not the shape of a retired episode: not provably stale, never cancelled.
                    actions.append(_escalate_only(key, o))
                else:
                    matched.append((o, w))
            _STRAY_SEEN[key] = {_order_id(o) for o, _w in matched}
            for o, w in matched:
                oid = _order_id(o)
                if oid in seen_before:
                    targets.append((o, w))
                else:
                    actions.append(StrayAction(key, oid, "seen"))
                    logger.warning(
                        f"Stop {oid} for {symbol} [{strategy}] is live on a closed position; it is "
                        "cancelled on the next check if the position is still closed"
                    )
        elif current:
            for o in live:
                w = next((w for w in watch if _row_matches_retired(o, w)), None)
                if w is not None:
                    targets.append((o, w))
                elif pos is not None and pos.sl_order_id and not _same_shape(o, pos):
                    actions.append(_escalate_only(key, o))
        elif not busy:
            # Position state unknown and no new stop being placed: never cancelled, escalated.
            # A busy key (a new position's stop is being placed or carried over) is left to
            # place_sl_order, which adopts or refuses that copy itself.
            for o in live:
                if any(_row_matches_retired(o, w) for w in watch):
                    actions.append(_escalate_only(key, o))
        for row, retired in targets:
            lock = _stop_lock(key)
            if lock.locked():
                break  # a submission for this key started meanwhile; look again next pass
            async with lock:
                # Checked again under the lock: since the decision above, a new position's stop
                # may have taken this order over or started being placed. A submission for the
                # key waits for this cancel and its verifying read, so it cannot take it over.
                if _order_id(row) in _protected_stop_ids(positions):
                    continue
                if flat_branch and _stop_busy(key):
                    continue
                actions.append(await _cancel_stray(key, row, retired, fetch_book, cancel))
    return actions


def _protected_stop_ids(positions: dict) -> set:
    """Stops never targeted: tracked, recorded current (_EPISODE_STOP) or an audited carry-over."""
    protected = {p.sl_order_id for p in positions.values() if p.sl_order_id}
    protected |= {oid for _owner, oid in _EPISODE_STOP.values() if oid}
    protected |= {r.order_id for r in _ADOPTION_AUDIT}
    return protected


def _stop_busy(key) -> bool:
    """A new position's stop is being placed or carried over on this key."""
    return bool(_EPISODE_OWNER.get(key)) or key in _COLLISION


def _same_shape(row: dict, pos: PositionStop) -> bool:
    try:
        return int(row.get("quantity", 0)) == int(pos.quantity) and _trigger_matches(
            float(row.get("trigger_price", 0) or 0), float(pos.trigger)
        )
    except (TypeError, ValueError):
        return False


def _escalate_only(key, row: dict) -> StrayAction:
    """An untracked stop that cannot be proved stale: never cancelled, escalated after 3 passes."""
    strategy, symbol, _action = key
    oid = _order_id(row)
    _STRAY_FAILURES[key] = _STRAY_FAILURES.get(key, 0) + 1
    if _STRAY_FAILURES[key] == 1:
        logger.warning(
            f"Stop {oid} for {symbol} [{strategy}] is live but is not the stop of the position; "
            "it is not cancelled automatically - check the order book"
        )
    return StrayAction(key, oid, "escalate_only")


async def _cancel_stray(key, row: dict, retired, fetch_book, cancel) -> StrayAction:
    """Cancel one stray stop, then read the book again and say only what the book proves."""
    strategy, symbol, _action = key
    oid = _order_id(row)
    try:
        await cancel(oid, strategy)
    except Exception:  # noqa: BLE001 - a failed request is checked against the book below
        logger.exception(f"Cancel request for stray stop {oid} on {symbol} [{strategy}] failed")
    book = await fetch_book()
    status = ""
    if book is not None:
        status = next(
            (_order_status(o) for o in book if isinstance(o, dict) and _order_id(o) == oid), ""
        )
    if status in _DEAD_ORDER_STATUSES:
        if retired is not None:
            retired.settled = True
        _STRAY_FAILURES.pop(key, None)
        _STRAY_ALERTED.discard(key)
        _STRAY_SEEN.get(key, set()).discard(oid)
        logger.warning(
            f"Stop {oid} for {symbol} [{strategy}] left over from an earlier entry was cancelled "
            "(confirmed by the order book)"
        )
        return StrayAction(key, oid, "cancelled")
    if status in ("complete", "partially filled"):
        if retired is not None:
            retired.settled = True  # kept in the watch for the record; never acted on again
        _STRAY_SEEN.get(key, set()).discard(oid)
        logger.critical(
            f"STRAY STOP FILLED | {symbol} [{strategy}]: stop {oid} left over from an earlier entry "
            "filled instead of cancelling, so the position changed. No automatic order was "
            "placed - check the position at the broker now."
        )
        return StrayAction(key, oid, "filled")
    _STRAY_FAILURES[key] = _STRAY_FAILURES.get(key, 0) + 1
    logger.error(
        f"Stop {oid} for {symbol} [{strategy}] left over from an earlier entry could not be "
        "confirmed cancelled; it will be tried again"
    )
    return StrayAction(key, oid, "unresolved")


async def resolve_pending_duplicate_stops(force: bool = False, only: tuple | None = None) -> list:
    """Retry duplicate-stop cleanup that an earlier call could not prove. Returns the keys settled.

    Safe to call every poll: an empty registry costs nothing, and each key is retried at most once
    per _DUPLICATE_RETRY_INTERVAL_S unless `force`. Fails closed: an unreadable book cancels
    nothing. It never cancels the last live stop: if the stop it meant to keep is not live, one
    live stop is promoted to be kept. A key whose submission is still in flight is skipped.
    """
    if not _PENDING_DUPLICATE_STOPS:
        return []
    from signal_engine.engine import api_client

    settled: list = []
    for key in _PENDING_DUPLICATE_STOPS.keys():
        if only is not None and key != only:
            continue
        entry = _PENDING_DUPLICATE_STOPS.get(key)
        if entry is None:
            continue
        now = time.monotonic()
        if not force and entry.last_try and now - entry.last_try < _DUPLICATE_RETRY_INTERVAL_S:
            continue
        if only is None and _stop_lock(key).locked():
            continue  # a submission is in flight; an explicit `only` caller already owns the key
        entry.last_try = now
        book = await api_client.fetch_orderbook()
        if book is None:
            entry.failures += 1
            continue
        outcome = await _reconcile_pending_key(key, entry, book, api_client)
        if outcome is None:
            continue  # deferred: an earlier stop may still be landing; not a failure
        if outcome:
            _PENDING_DUPLICATE_STOPS.discard(key)
            settled.append(key)
        else:
            entry.failures += 1
    return settled


async def _reconcile_pending_key(key: tuple, entry, book: list, api_client) -> bool | None:
    """One reconcile pass for one pending key against an already-read book.

    True when settled, False when it could not be proved clean, None when deferred (an earlier
    submission may still land, or has just landed and not been adopted: flag and entry are kept,
    no failure counted). A settle that dropped the unconfirmed flag also drops the in-flight
    stamp, so a stale stamp cannot hold a later episode of the same key.
    """
    outcome = await _reconcile_pending_key_pass(key, entry, book, api_client)
    if outcome is True and key not in _UNCONFIRMED_SL:
        _INFLIGHT_SEEN.pop(key, None)
    return outcome


async def _reconcile_pending_key_pass(key: tuple, entry, book: list, api_client) -> bool | None:
    strategy, symbol, action = key
    live_rows = protective_orders(book, symbol, strategy, action)
    live = [_order_id(o) for o in live_rows]
    status_by_id = {_order_id(o): _order_status(o) for o in book if isinstance(o, dict)}
    # BUG-059 rules (sandbox only; False on a live broker, so the passes below are unchanged).
    episode_open = (
        sandbox_stop_rules() and key not in _SCAN_BEFORE_CLEAR and _episode_hold_open(key)
    )
    if len(live) <= 1:
        keep = entry.keep_id
        if episode_open and live == [keep] and not _is_episode_copy(key, live_rows[0]):
            # A stop of another level was kept (adopted) while this episode's copy may still land.
            # Settling now would forget the key, and a copy landing later would sit beside it with
            # nothing to remove it. Held until the copy lands (then swept) or the hold ends.
            return None
        if not live and key not in _SCAN_BEFORE_CLEAR and _inflight_pending(key):
            # The deferral belongs to the current episode only: a new position with another
            # owner retires the old episode (retire_episode drops this stamp), so it is not held
            # here, and a late old stop is left to resolve_stray_stops. An empty owner keeps the
            # old per-key deferral.
            return None
        if len(live) == 1 and not keep and key not in _SCAN_BEFORE_CLEAR and _inflight_pending(key):
            # The original in-flight stop has landed but nothing has adopted it. Settling here
            # would drop the flag and let the tracker's next retry skip the book scan and send a
            # twin (PFC and BSE 2026-12-01). Keep the flag and the entry: place_sl_order reads
            # the book first, adopts this stop and ends the episode. The 300 s bound still runs
            # from the first refusal (the stamp is not refreshed), after which this settles.
            return None
        if not live or not keep or live[0] == keep:
            _clear_unconfirmed(key)
            return True
        if keep not in status_by_id and time.monotonic() - entry.since < _KEEP_LAG_TTL_S:
            return False  # the kept stop may still be landing; the lone live stop may be a twin
        if keep not in status_by_id:
            logger.error(
                f"Duplicate SL watch for {symbol} [{strategy}] dropped: kept stop {keep} never appeared "
                f"on the book in {_KEEP_LAG_TTL_S:.0f}s (live: {live})"
            )
        _clear_unconfirmed(key)
        return True
    if episode_open and not entry.keep_id and entry.prior_keep not in live:
        copies = [o for o in live_rows if _is_episode_copy(key, o)]
        if copies and len(copies) < len(live_rows):
            # This episode's unknown-outcome copy has landed beside a stop of another shape.
            # The first stop in the book is not a safe choice here: place_sl_order (the tracker's
            # retry) reads the book and applies the owner's rules - a working stop of the position's
            # quantity is kept and the copy removed; a larger stop gives way to the copy.
            return None
    if entry.keep_id in live:
        keep = entry.keep_id
    elif entry.prior_keep in live:
        keep = entry.prior_keep  # the stop kept before an in-flight refusal cleared the id
    elif _EPISODE_STOP.get(key, ("", ""))[1] and _EPISODE_STOP[key][1] in live:
        keep = _EPISODE_STOP[key][1]  # the current position's own stop, never live[0] over it
    else:
        keep = ""  # no stop is known to be ours: the first in the book (below)
    if sandbox_stop_rules() and key in _UNCONFIRMED_SL and _EPISODE_SHAPES.get(key):
        # BUG-059: a stop larger or smaller than the position is not a valid protective stop, and a
        # stop confirmed before this episode's copy is kept over the copy (never cancelled to get
        # the tighter level). Applies when no kept stop was chosen above, or it has a wrong size.
        qtys = {q for q, _t in _EPISODE_SHAPES[key].shapes}
        by_id = {_order_id(o): o for o in live_rows}
        if not keep or (_row_shape(by_id[keep]) or (0, 0.0))[0] not in qtys:
            sized = [
                o
                for o in live_rows
                if (_row_shape(o) or (0, 0.0))[0] in qtys and not _is_retired_copy(key, o)
            ]
            sized.sort(key=lambda o: _is_episode_copy(key, o))
            if sized:
                keep = _order_id(sized[0])
    if not keep:
        keep = live[0]
    entry.keep_id = keep
    entry.prior_keep = ""
    first_read = [book]  # reuse the read: the order book endpoint is rate limited

    async def fetch_book():
        return first_read.pop() if first_read else await api_client.fetch_orderbook()

    sweep = await cancel_live_protective_orders(
        symbol, strategy, action, keep_id=keep, fetch_book=fetch_book, cancel=api_client.cancel_order
    )
    if sweep.confirmed_cancelled:
        logger.warning(
            f"Duplicate SL for {symbol} confirmed cancelled by the order book: "
            f"{list(sweep.confirmed_cancelled)} (kept {keep})"
        )
    if sweep.executed:
        logger.error(
            f"Duplicate SL for {symbol} FILLED instead of cancelling: {list(sweep.executed)} - "
            "the position changed, verify it against the broker"
        )
    if sweep.clear:
        return True
    logger.error(
        f"Duplicate SL check for {symbol} could not be completed: unresolved={list(sweep.unresolved)} "
        f"(kept {keep}, cancel requested {list(sweep.cancelled)}, book readable={sweep.readable}); "
        "a duplicate stop may still be live and will be retried"
    )
    return False


async def _await_resting_sl_order(
    order: Order, trigger_price: float, since: datetime | None = None
) -> tuple[TradeResult | None, bool]:
    """Poll for the resting SL after a TIMEOUT, giving a backed-up server time to book it.

    A timeout can mean the OpenAlgo server is stalled, not that the order was dropped: on
    2026-10-01 the server sat ~48s behind on /api/strategy-pnl, so an immediate orderbook
    read found nothing, the SL was re-sent four times, and all five reached the sandbox
    once it caught up (net long 684 on a 171 short). Wait `sl_timeout_settle_seconds`
    before each of `sl_timeout_verify_attempts` reads so a late order is adopted, not duplicated.

    Returns (order or None, readable). `readable` is False when no read succeeded, so the
    caller cannot treat "not found" as proof that the order never landed.
    """
    attempts = int(getattr(settings, "sl_timeout_verify_attempts", 3))
    settle = float(getattr(settings, "sl_timeout_settle_seconds", 3.0))
    readable = False
    for _ in range(max(1, attempts)):
        await asyncio.sleep(settle)
        found, ok = await _scan_resting_sl_order(order, trigger_price, since=since)
        readable = readable or ok
        if found is not None:
            return found, True
    return None, readable


async def _find_resting_sl_order(order: Order, trigger_price: float) -> TradeResult | None:
    """Look for a resting SL-M order on the broker matching `order`, to recover from an
    ambiguous client-side TIMEOUT before place_sl_order retries and creates a duplicate.
    """
    return (await _scan_resting_sl_order(order, trigger_price))[0]


def _filled_since(row: dict, since: datetime) -> bool:
    """True when `row` carries a parseable broker timestamp at or after `since`.

    Stricter than api_client.find_recent_complete_order_id: an unparseable stamp does NOT match
    here, because adopting an unrelated old fill would leave the position without a stop.
    """
    # The shared parser reads the sandbox stamp and Flattrade's day-first stamps (and ISO with an
    # offset, converted to IST); a sandbox-only parse rejected every live Flattrade row.
    from signal_engine.engine.order_reconcile import parse_broker_stamp

    stamp = parse_broker_stamp(row.get("timestamp") or row.get("order_timestamp"))
    return stamp is not None and stamp >= since


async def _scan_resting_sl_order(
    order: Order, trigger_price: float, fetch_book=None, since: datetime | None = None
) -> tuple[TradeResult | None, bool]:
    """One orderbook read. Returns (match or None, readable).

    Matches on symbol + action + quantity + trigger_price (within a tick) among orders
    still working (not yet filled/cancelled/rejected). `readable` is False when the book
    could not be read at all (an empty book is readable).
    """
    if fetch_book is None:
        from signal_engine.engine.api_client import fetch_orderbook as fetch_book

    book = await fetch_book()
    if book is None:
        return None, False
    for o in book:
        if not isinstance(o, dict):
            continue
        if str(o.get("symbol", "")).upper() != order.symbol.upper():
            continue
        if str(o.get("action", "")).upper() != order.action.value:
            continue
        # Another strategy's stop on the same netted symbol is its own protection: never adopt it.
        # A row with no strategy tag is still matched (legacy rows, as before).
        row_strategy = str(o.get("strategy", "")).upper()
        if row_strategy and row_strategy != order.strategy_tag.upper():
            continue
        row_type = str(o.get("pricetype") or o.get("price_type") or "").upper()
        if row_type and row_type not in _STOP_PRICE_TYPES:
            continue
        try:
            if int(o.get("quantity", 0)) != order.quantity:
                continue
        except (TypeError, ValueError):
            continue
        try:
            if not _trigger_matches(float(o.get("trigger_price", 0) or 0), trigger_price):
                continue
        except (TypeError, ValueError):
            continue
        status = _order_status(o)
        fired = False
        if status not in _LIVE_ORDER_STATUSES:
            # A stop that landed and already triggered shows "complete": adopt it only when it
            # was filled after this episode began, so the tracker closes the position through its
            # normal stop-filled path instead of a new stop going onto a flat position.
            if not (status == "complete" and since is not None and _filled_since(o, since)):
                continue
            fired = True
        order_id = str(o.get("orderid") or o.get("order_id") or "")
        if order_id:
            return (
                TradeResult(
                    order_id=order_id,
                    status=OrderStatus.SUCCESS,
                    message="recovered after timeout (already triggered)" if fired else "recovered after timeout",
                ),
                True,
            )
    return None, True


def _order_status(row: dict) -> str:
    return str(row.get("order_status") or row.get("status") or "").lower().replace("_", " ")


def _order_id(row: dict) -> str:
    return str(row.get("orderid") or row.get("order_id") or "")


def protective_orders(book: list, symbol: str, strategy: str, action: str) -> list[dict]:
    """Live stop orders of one strategy on one symbol and side.

    Strategy is matched exactly: another strategy's stop on the same netted symbol is its own
    protection and must never be cancelled. A row with no strategy tag is not selected.
    """
    return [
        o
        for o in book
        if isinstance(o, dict)
        and str(o.get("symbol", "")).upper() == symbol.upper()
        and str(o.get("strategy", "")).upper() == strategy.upper()
        and str(o.get("action", "")).upper() == action.upper()
        and str(o.get("pricetype") or o.get("price_type") or "").upper() in _STOP_PRICE_TYPES
        and _order_status(o) in _LIVE_ORDER_STATUSES
        and _order_id(o)
    ]


@dataclass(frozen=True)
class StopSweep:
    """Outcome of cancel_live_protective_orders.

    clear: a fresh order book read shows no live protective order left (besides keep_id).
    readable: False when an order book read failed, so clear=False means "unknown", not "live".
    cancelled: ids a cancel REQUEST was sent for. This is not proof of anything: a request can
        fail yet the order is cancelled, or succeed yet the order stays live.
    confirmed_cancelled: ids the fresh verification read shows cancelled, rejected or expired.
    unresolved: ids still live in the verification read, or all targets when it was unreadable.
    executed: ids that were filled, fully or partly, by the time of the verification read -
        the position has changed and the caller must not trust its own quantity.
    """

    clear: bool
    cancelled: tuple[str, ...] = ()
    executed: tuple[str, ...] = ()
    readable: bool = True
    confirmed_cancelled: tuple[str, ...] = ()
    unresolved: tuple[str, ...] = ()


async def cancel_live_protective_orders(
    symbol: str,
    strategy: str,
    action: str,
    keep_id: str = "",
    *,
    fetch_book=None,
    cancel=None,
    settle_s: float = 0.5,
) -> StopSweep:
    """Cancel every live protective order of `strategy` on `symbol`, then verify with a fresh read.

    This does not trust a tracked order id: a timed-out stop request can land late and leave
    a second live stop the tracker never heard of. Fails closed: an unreadable book, or an
    order still live after the cancel, returns clear=False.
    """
    if fetch_book is None or cancel is None:
        from signal_engine.engine import api_client

        fetch_book = fetch_book or api_client.fetch_orderbook
        cancel = cancel or api_client.cancel_order
    key = (strategy.upper(), symbol.upper(), action.upper())

    book = await fetch_book()
    if book is None:
        return StopSweep(clear=False, readable=False)
    targets = [_order_id(o) for o in protective_orders(book, symbol, strategy, action)]
    targets = [t for t in targets if t != keep_id]
    if not targets:
        # An empty book while an earlier stop may still be landing keeps the flag (see R2);
        # a stop on the book (keep_id) or a time-exit key (_SCAN_BEFORE_CLEAR) clears as before.
        # The kept flag belongs to the position's episode: tracker.unregister retires it when
        # the position closes, and a re-entry with another owner retires it before sending, so
        # it no longer holds a new position's stop; a late old stop goes to the stray watch.
        # Callers with an empty owner keep the old per-key hold.
        empty = not protective_orders(book, symbol, strategy, action)
        if not (empty and key not in _SCAN_BEFORE_CLEAR and _inflight_pending(key)):
            _clear_unconfirmed(key)
        return StopSweep(clear=True)

    for order_id in targets:
        await cancel(order_id, strategy)

    still_live: list[str] = []
    for read in range(2):
        if read:
            await asyncio.sleep(settle_s)  # a lagging book can show a just-cancelled stop as live
        book = await fetch_book()
        if book is None:
            return StopSweep(
                clear=False, cancelled=tuple(targets), readable=False, unresolved=tuple(targets)
            )
        still_live = [
            _order_id(o) for o in protective_orders(book, symbol, strategy, action)
            if _order_id(o) != keep_id
        ]
        if not still_live:
            break
    filled = tuple(
        _order_id(o)
        for o in book
        if isinstance(o, dict)
        and _order_id(o) in targets
        and _order_status(o) in ("complete", "partially filled")
    )
    if not still_live:
        _clear_unconfirmed(key)
    status_by_id = {_order_id(o): _order_status(o) for o in book if isinstance(o, dict)}
    confirmed = tuple(t for t in targets if status_by_id.get(t) in _DEAD_ORDER_STATUSES)
    return StopSweep(
        clear=not still_live,
        cancelled=tuple(targets),
        executed=filled,
        confirmed_cancelled=confirmed,
        unresolved=tuple(t for t in targets if t in still_live),
    )


async def send_bracket_legs(
    signal: Signal,
    quantity: int,
    entry_order_id: str,
) -> tuple[TradeResult, TradeResult | None]:
    """Place SL leg only for a bracket order.

    Indian brokers treat the first SELL as an exit from the long, and any second
    SELL (even a TP LIMIT) as a new short position requiring full margin. Placing
    both SL and TP simultaneously therefore always results in one of them being
    rejected with FUND LIMIT INSUFFICIENT.

    Strategy: Place only the SL-M order here (safety-critical). TP exit is driven
    by TradingView TP HIT signal -> _handle_exit pipeline.

    Returns (sl_result, None) always — tp_result slot reserved for future use.
    """
    sl_result = await place_sl_order(
        symbol=signal.symbol,
        exchange=signal.exchange or settings.exchange,
        direction=signal.direction,
        quantity=quantity,
        sl_price=signal.sl,
        product=signal.product or resolved_product(settings, signal.strategy),
        strategy_tag=signal.strategy,
        owner=entry_order_id or "",
    )
    # TP exit via TradingView TP HIT signal -> _handle_exit (not a broker order)
    return sl_result, None
