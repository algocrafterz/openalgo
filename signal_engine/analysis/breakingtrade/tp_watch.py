"""Wires trigger.py's already-computed staged target ladder through to the SAME staged-TP and
runner-SL-trailing mechanism ORB/BREAKOUT already use, instead of a separate one.

WHY THIS EXISTS

trigger.plan_trade() / trigger.plan_trade_watchlist() both compute the same three target levels
(1.0R/1.5R/2.0R of the IB range) and a day-type-aware split, but alert_trade_signal() only ever
sent the first level as a flat TP - the rest was computed and discarded, so every BreakingTrade
/ BreakingTrade-Watchlist position exited 100% at TP1 with no partial booking and no SL trailing
as price ran. The engine already has real, hardened infrastructure for exactly this - staged
partial exits via ExitQtyPct, and a runner stop that ratchets to each TP level hit (main.py's
_resolve_exit_qty / compute_next_tp / TP_LEVEL_R multipliers) - built for ORB/BREAKOUT, which
are PineScript strategies watching every tick on their own chart and firing a "TP HIT" alert
the instant a level crosses. This module is the BreakingTrade-side equivalent of that PineScript
alert, driven from Python instead - for BOTH BreakingTrade strategies (see _WATCHED_STRATEGIES
below; BREAKINGTRADE-WATCHLIST was excluded until 2026-09-23, meaning those positions had no
way to exit at their own stated target at all - see _WATCHED_STRATEGIES' comment).

CADENCE: NOT TIED TO THE SCANNER'S 5-15 MINUTE SCHEDULE
check() needs nothing from a scan poll - only an open position (trades.db) and a live quote
(OpenAlgo's own /api/v1/quotes, via eod_summary.fetch_ltp - never the scanner's own scraped
price, which can be a poll cycle old). __main__.py's _watch() calls it on the poller's own
outer loop, which already runs every ~20s all day regardless of whether a scan poll is due -
so this checks roughly as often as that loop iterates, not once per 5-15 minute scan window.
Still not tick-level like PineScript watching its own chart - a level can still be crossed and
run past, or reverse, within a ~20s gap - but the gap is the loop's own cadence, not the much
coarser scanner schedule it happened to inherit at first.

WHY THE SPLIT IS A FIXED DEFAULT, NOT DAY-TYPE-AWARE (YET)
trigger.py computes a different split for trend days (ride more of the position) vs normal
days (book early) - a real, deliberate distinction. Reproducing it here would need the split
persisted somewhere at signal time and correlated back to the right open position later, across
two different processes (the poller, which computes it, and the trading engine, which executes
independently and doesn't share memory or a clock). That correlation problem is solvable but is
its own separate piece of work with its own failure modes; shipping a single fixed default
first, on a mechanism nothing has exercised with a real signal yet, is the smaller thing to get
right before adding a second dimension of complexity. See DEFAULT_SPLIT below.
"""

from __future__ import annotations

from datetime import datetime

from signal_engine.intake import ingest_outbox
from signal_engine.analysis.breakingtrade import alerts, eod_summary, flip_watch, runner_path

# Both strategies the scanner trades, paired with the alert `kind` their TP-hit exit routes
# to - the same (strategy, channel) pairing __main__.py's _emit_trade_signals() uses for their
# ENTRY signals, kept in sync with alerts.py's _CHANNEL_GROUP_BY_KIND. Originally BREAKINGTRADE
# only: BREAKINGTRADE-WATCHLIST positions had no mechanism to ever report a TP hit, so they
# could only close via SL, the no-progress stall logic, or the scheduled time-exit - never a
# clean exit at the price their own signal promised. Confirmed 2026-09-23, fixed by watching
# both here instead of just one.
_WATCHED_STRATEGIES = (
    ("BREAKINGTRADE", "trade_signal"),
    ("BREAKINGTRADE-WATCHLIST", "trade_signal_watchlist"),
    # 2026-10-28: the range-integrity version, same staged exits as BREAKINGTRADE.
    ("BREAKINGTRADE-RI", "trade_signal_ri"),
    # 2026-12-29: the TPO tail version - ONE target, 100% out there (see _LEVELS_BY_STRATEGY).
    ("BREAKINGTRADE-TAIL", "trade_signal_tail"),
)

# Same R-multiples as main.py's _TP_LEVEL_R_MULTIPLIERS (TP1/TP1.5/TP2 subset - BreakingTrade's
# own ladder, trigger.TARGET_IB_MULTIPLES, is exactly (1.0, 1.5, 2.0), so it lines up with the
# engine's EXISTING hard-coded TP1/TP1.5/TP2 labels with no changes needed there.
_LEVEL_SEQUENCE = ("TP1", "TP1.5", "TP2")
_LEVEL_MULTIPLIER = {"TP1": 1.0, "TP1.5": 1.5, "TP2": 2.0}

# trigger.DEFAULT_SPLIT (0.50, 0.30, 0.20) - fractions of the ORIGINAL position. See the module
# docstring for why this doesn't yet vary by day type the way trigger.py's own computation does.
DEFAULT_SPLIT = (0.50, 0.30, 0.20)

#: Per-strategy (levels, split) overrides of the staged ladder above. A strategy absent here
#: keeps TP1/TP1.5/TP2 with DEFAULT_SPLIT. BREAKINGTRADE-TAIL has a single target and exits the
#: tp_levels.TP1 of its config profile (1.0 = the whole position); no TP1.5/TP2 is ever sent for it.
_LEVELS_BY_STRATEGY = {
    "BREAKINGTRADE-TAIL": (("TP1",), (1.0,)),
}


def _tp1_fraction(strategy: str) -> float:
    """The fraction of the position the strategy's profile books at TP1 (tp_levels.TP1), 1.0 if
    the profile sets none. A value outside (0, 1] is a config error, never a silent default."""
    from signal_engine.common.config import multi_tp_active, settings

    if not multi_tp_active(settings, strategy):
        return 1.0  # multi_tp_enabled false: book-all at TP1
    profile = (getattr(settings, "strategy_profiles", None) or {}).get(strategy.upper(), {})
    fraction = (profile.get("tp_levels") or {}).get("TP1", 1.0)
    if not 0.0 < fraction <= 1.0:
        raise ValueError(f"{strategy}: tp_levels.TP1 must be above 0 and at most 1, got {fraction!r}")
    return float(fraction)


def _levels_for(strategy: str, direction: str | None = None) -> tuple:
    """(levels, split) this strategy's positions are managed with.

    A single-target strategy books `tp_levels.TP1` of the position at TP1. Below 1.0 the split is
    (fraction, rest): _exit_qty_pct_of_remaining then sends that percentage, and the remainder
    is left to the engine (its stop, the time exit). No later level is ever sent for it.

    `direction` ("LONG"/"SHORT") applies the profile's multi_tp_sides: a side that is not listed
    books 100% at TP1 (same answer as the engine's multi_tp_active for that position).
    """
    if strategy in _LEVELS_BY_STRATEGY:
        from signal_engine.common.config import multi_tp_active, settings, tp2_r_for

        levels, _ = _LEVELS_BY_STRATEGY[strategy]
        if not multi_tp_active(settings, strategy, direction):
            return (levels, (1.0,))
        fraction = _tp1_fraction(strategy)
        if fraction >= 1.0:
            return (levels, (1.0,))
        if tp2_r_for(settings, strategy, direction) is not None:
            # Optional TP2: closes whatever the runner still holds (last level = 100%).
            return (("TP1", "TP2"), (fraction, 1.0 - fraction))
        return (levels, (fraction, 1.0 - fraction))
    return (_LEVEL_SEQUENCE, DEFAULT_SPLIT)


def _next_level(last_level: str | None, levels: tuple = _LEVEL_SEQUENCE) -> str | None:
    """The level after `last_level` in `levels`, or the first level if None, or None if
    `last_level` is already the final one (or not one of `levels`)."""
    if last_level is None:
        return levels[0]
    if last_level not in levels:
        return None
    idx = levels.index(last_level)
    return levels[idx + 1] if idx + 1 < len(levels) else None


def _expected_price(
    entry: float, tp1: float, level: str, direction: str, multiplier: float | None = None
) -> float:
    """Price of `level`, derived from TP1's R-distance - identical formula to main.py's
    _tp_level_price()/compute_next_tp(), so the level this module reports crossed is the exact
    same price the engine will independently derive when it processes the exit."""
    r_distance = abs(tp1 - entry)
    sign = 1 if direction == "LONG" else -1
    multiplier = _LEVEL_MULTIPLIER[level] if multiplier is None else multiplier
    return entry + sign * multiplier * r_distance


def _exit_qty_pct_of_remaining(split: tuple, level_index: int) -> float:
    """Convert a split expressed as fractions of the ORIGINAL position into the ExitQtyPct the
    engine expects - a fraction of what is currently OPEN, since main.py reduces the tracked
    quantity after each partial exit and applies the next ExitQtyPct against that smaller
    figure (the same convention PineScript's own ExitQtyPct already follows). The final level
    always closes 100% of whatever remains, matching "no next TP level = full exit"."""
    if level_index >= len(split) - 1:
        return 100.0
    already_exited = sum(split[:level_index])
    remaining_before = 1.0 - already_exited
    if remaining_before <= 0:
        return 100.0
    return min(100.0, (split[level_index] / remaining_before) * 100.0)


def _last_level_hit(symbol: str, since: str, strategy: str) -> str | None:
    """Highest TP level already fired for this position's current entry - read from our own
    delivery record (outbox table), not trades.db, since trades.db has no dedicated tp_level
    column to query against.

    Filtered by `strategy` too, not just `symbol`: BREAKINGTRADE and BREAKINGTRADE-WATCHLIST
    can both be open on the same symbol at once (confirmed real: BANDHANBNK on 2026-09-23) -
    without this, the two positions' TP1/TP1.5/TP2 progress would be read as one shared state.

    Only a row the engine has, or is about to have, counts as "hit": delivered = 1, or an outbox
    row still pending, claimed, or unconfirmed (an exit that may have sold: it failed at or after
    the order step, or a restart found it claimed with no ledger row; never repeated blind, and
    an operator resolving it does not change that). A row the engine DECLINED, EXPIRED or could not dispatch (FAILED)
    never became an exit, so counting it would dedup out any retry and leave that position
    silently stuck at the previous level forever. It is retried on the next poll instead.
    """
    # datetime() on BOTH sides, not a raw string compare. trades.db writes executed_at with
    # datetime.isoformat() ("2026-09-11T11:46:43.327851") while this database writes
    # created_at with a space ("2026-09-11 14:52:16"), and at index 10 ' ' (0x20) sorts
    # BELOW 'T' (0x54) - so a LATER alert always compared as smaller, the filter matched
    # nothing, and this function returned None every time. _next_level(None) is "TP1", so
    # the watcher re-sent TP1 on every poll for as long as the position stayed open: five
    # times for AXISBANK on 2026-09-11 between 14:52 and 14:54. Each carries ExitQtyPct 50,
    # so against a live position that is half the remainder exited, five times over.
    with alerts._connect() as conn:
        marks = ",".join("?" for _ in ingest_outbox.LEVEL_SENT_STATUSES)
        rows = conn.execute(
            f"SELECT scan FROM outbox WHERE kind = 'tp_hit' AND symbol = ? AND strategy = ? "
            f"AND {alerts.SINCE_CLAUSE} AND (delivered = 1 OR engine_status IN ({marks}))",
            (symbol, strategy, since, *ingest_outbox.LEVEL_SENT_STATUSES),
        ).fetchall()
    hit = {r[0] for r in rows}
    last = None
    for level in _LEVEL_SEQUENCE:
        if level in hit:
            last = level
    return last


def _send_tp_hit(
    symbol: str,
    direction: str,
    price: float,
    level: str,
    exit_qty_pct: float,
    strategy: str,
    kind: str,
) -> None:
    """Canonical EXIT alert, the exact shape normalizer.py already produces for ORB's PineScript
    TP-HIT alerts (Entry/SL as 0.0 placeholders - the engine looks up the real position from its
    own tracker, not from this message) - so no special case is needed anywhere downstream.

    Queued on `kind` (trade_signal for BREAKINGTRADE, trade_signal_watchlist for
    BREAKINGTRADE-WATCHLIST) so the exit lands on the SAME channel its entry did - matching
    every other per-strategy channel split in this module (see alerts.py's docstring).

    Always records the attempt - see _last_level_hit for which outbox states count as sent.
    """
    message = "\n".join(
        [
            f"{strategy} EXIT",
            f"Symbol: {symbol}",
            "Entry: 0.0",
            "SL: 0.0",
            f"TP: {price}",
            f"TPLevel: {level}",
            f"ExitQtyPct: {exit_qty_pct:.1f}",
        ]
    )
    # No Telegram: the row IS the exit instruction. It is written as an outbox row for the
    # engine's drain (signal_engine/intake/ingest_outbox.py), routed to the entry's strategy channel.
    alerts.record(
        "tp_hit",
        message,
        symbol=symbol,
        direction=direction,
        scan=level,
        strategy=strategy,
        deliver=False,
        engine_kind=kind,
    )


def check(captured_at: datetime) -> int:
    """For every open BreakingTrade / BreakingTrade-Watchlist position, check whether price has
    reached its next staged target; if so, send the exit alert that drives a real partial (or
    final) exit through the engine's existing multi-TP pipeline. Returns how many exit alerts
    were sent this poll, across both strategies."""
    today = captured_at.strftime("%Y-%m-%d")
    sent = 0
    # One quote per symbol per pass: two strategies often hold the same name, and every quote
    # spends the broker data window shared with the rest of the platform.
    quotes: dict[str, float | None] = {}
    for strategy, kind in _WATCHED_STRATEGIES:
        positions = flip_watch._open_positions(today, strategy=strategy)
        for symbol, pos in positions.items():
            # Per position: the booking depends on its side (multi_tp_sides).
            levels, split = _levels_for(strategy, pos["direction"])
            last_level = _last_level_hit(symbol, pos["executed_at"], strategy)
            level = _next_level(last_level, levels)
            if level is None:
                continue  # already booked out at the final target

            if symbol not in quotes:
                quotes[symbol] = eod_summary.fetch_ltp(symbol)
            ltp = quotes[symbol]
            if ltp is None:
                continue

            multiplier = None
            if level == "TP2" and strategy in _LEVELS_BY_STRATEGY:
                from signal_engine.common.config import settings, tp2_r_for

                multiplier = tp2_r_for(settings, strategy, pos["direction"])
            expected = _expected_price(pos["entry"], pos["tp"], level, pos["direction"], multiplier)
            crossed = ltp >= expected if pos["direction"] == "LONG" else ltp <= expected
            if not crossed:
                continue

            level_index = levels.index(level)
            exit_qty_pct = _exit_qty_pct_of_remaining(split, level_index)
            _send_tp_hit(symbol, pos["direction"], ltp, level, exit_qty_pct, strategy, kind)
            sent += 1
    # DATA CAPTURE ONLY, after every exit of this pass has been decided and sent. Result unused;
    # runner_path.capture_pass swallows its own errors, the try/except is a second guard.
    try:
        tail_open = runner_path.open_positions(today)
        if tail_open:
            runner_path.capture_pass(captured_at, tail_open, quotes, eod_summary.fetch_ltp)
    except Exception:  # noqa: BLE001
        pass
    return sent
