"""Signal validation against trading rules and risk constraints."""

import time

from signal_engine.common.config import has_no_take_profit, settings
from signal_engine.engine.models import Direction, Signal, ValidationResult, ValidationStatus

# Float noise allowance on the stop-distance ratio. A stop placed at exactly close x floor
# computes to a ratio a few ULPs below the floor (0.0029999999999999615 for a 0.30% floor), so a
# strict '<' rejected valid signals as "0.3000% below minimum 0.3000%" (2026-10-14). 1e-9 of the
# ratio is 0.0001% of the entry price: noise only, far below any real stop distance.
_SL_FLOOR_EPS = 1e-9

# In-memory duplicate tracker: (strategy, symbol, direction, tp_level or entry) -> timestamp
_recent_signals: dict[tuple[str, str, str, object], float] = {}


def _cleanup_stale_entries() -> None:
    now = time.time()
    stale_keys = [
        k for k, ts in _recent_signals.items()
        if now - ts > settings.duplicate_window_seconds
    ]
    for k in stale_keys:
        del _recent_signals[k]


def validate(signal: Signal) -> ValidationResult:
    """Validate a signal against trading rules.

    Checks run in order; the first failure wins. EXIT signals take a short path —
    TP HIT alerts synthesize Entry: 0.0, so SL/TP/R:R checks do not apply to them.
    """
    for check in _CHECKS:
        result = check(signal)
        if result is not None:
            return result
    return ValidationResult(status=ValidationStatus.VALID)


def _check_blacklist(signal: Signal):
    """Symbol blacklist — global then strategy-specific.

    Runs before the EXIT short path is taken, but skips EXIT signals: an open
    position must still be closable even if its symbol was blacklisted since entry.
    """
    if signal.direction == Direction.EXIT:
        return None
    symbol_upper = signal.symbol.upper()
    if symbol_upper in settings.blacklist.get("_GLOBAL", frozenset()):
        return ValidationResult(
            status=ValidationStatus.IGNORED,
            reason=f"{signal.symbol} is blacklisted (global)",
        )
    if symbol_upper in settings.blacklist.get(signal.strategy.upper(), frozenset()):
        return ValidationResult(
            status=ValidationStatus.IGNORED,
            reason=f"{signal.symbol} is blacklisted for {signal.strategy}",
        )
    return None


def _check_exit_shortpath(signal: Signal):
    """EXIT signals need only a symbol — they close, they do not open.

    Levelled exits (TP1/TP1.5/SL) still go through dedup on the way out: PineScript emits
    each level exactly once per trade, so a repeat is a delivery artefact rather than a
    second instruction. A bare EXIT carries no level and stays retryable — a manual or
    safety close must always be able to fire again after a failed attempt.
    """
    if signal.direction != Direction.EXIT:
        return None
    if not signal.symbol or signal.symbol.strip() == "":
        return ValidationResult(status=ValidationStatus.INVALID, reason="EXIT: symbol required")
    if signal.tp_level:
        return _check_duplicate(signal) or ValidationResult(status=ValidationStatus.VALID)
    return ValidationResult(status=ValidationStatus.VALID)


def _check_prices_positive(signal: Signal):
    """Entry, SL and TP must all be real prices."""
    if signal.entry <= 0:
        return ValidationResult(status=ValidationStatus.INVALID, reason="Entry must be positive")
    if signal.sl <= 0:
        return ValidationResult(status=ValidationStatus.INVALID, reason="SL must be positive")
    if has_no_take_profit(signal.strategy):
        # take_profit: none. 0 is the only valid value, so a target can never sneak in.
        if signal.tp != 0:
            return ValidationResult(
                status=ValidationStatus.INVALID,
                reason=f"{signal.strategy} has no take-profit; TP must be 0 (none), got {signal.tp}",
            )
        return None
    if signal.tp <= 0:
        return ValidationResult(status=ValidationStatus.INVALID, reason="TP must be positive")
    return None


def _check_price_ordering(signal: Signal):
    """SL and TP must sit on the correct side of entry for the trade direction."""
    if signal.direction == Direction.LONG and signal.sl >= signal.entry:
        return ValidationResult(
            status=ValidationStatus.INVALID, reason="LONG: SL must be below entry"
        )
    if signal.direction == Direction.SHORT and signal.sl <= signal.entry:
        return ValidationResult(
            status=ValidationStatus.INVALID, reason="SHORT: SL must be above entry"
        )
    if has_no_take_profit(signal.strategy):
        return None  # no target to order against entry
    if signal.direction == Direction.LONG and signal.tp <= signal.entry:
        return ValidationResult(
            status=ValidationStatus.INVALID, reason="LONG: TP must be above entry"
        )
    if signal.direction == Direction.SHORT and signal.tp >= signal.entry:
        return ValidationResult(
            status=ValidationStatus.INVALID, reason="SHORT: TP must be below entry"
        )
    return None


def _check_reward_risk(signal: Signal):
    """Reward:risk must clear the configured floor.

    Rounded to 2dp to avoid floating-point edge cases like 0.54/0.54 = 0.9999.
    """
    if has_no_take_profit(signal.strategy):
        return None  # no target, so no reward:risk; the exit is the trailing stop
    risk = abs(signal.entry - signal.sl)
    if risk <= 0:
        return None
    rr_ratio = round(abs(signal.tp - signal.entry) / risk, 2)
    floor = _min_rr_for(signal.strategy)
    if rr_ratio < floor:
        return ValidationResult(
            status=ValidationStatus.IGNORED,
            reason=f"R:R {rr_ratio:.2f} below minimum {floor}",
        )
    return None


def _min_rr_for(strategy: str) -> float:
    """The reward:risk floor for this strategy: strategy_profiles.<TAG>.min_rr when set,
    else the global risk.min_rr. Same inherit-when-absent convention as _min_sl_pct_for."""
    profile = settings.strategy_profiles.get((strategy or "").upper(), {})
    override = profile.get("min_rr")
    return settings.min_rr if override is None else float(override)


def _check_sl_distance(signal: Signal):
    """Reject stops so tight that slippage alone would trigger them."""
    floor = _min_sl_pct_for(signal.strategy)
    if floor <= 0:
        return None
    sl_pct = abs(signal.entry - signal.sl) / signal.entry
    if sl_pct < floor - _SL_FLOOR_EPS:
        return ValidationResult(
            status=ValidationStatus.IGNORED,
            reason=f"SL distance {sl_pct:.4%} below minimum {floor:.4%}",
        )
    return None


def _min_sl_pct_for(strategy: str) -> float:
    """The stop-distance floor for this strategy, falling back to the global one.

    Stop geometry is a property of the strategy, not of the account: an ORB stop sits at a
    fraction of the opening range while a key-level stop sits 0.35 ATR beyond the level,
    which is several times tighter. One global floor cannot serve both — the ORB-calibrated
    0.5% rejected all 7 BREAKOUT signals on 2026-08-24.
    """
    profile = settings.strategy_profiles.get(strategy.upper(), {})
    override = profile.get("min_sl_pct")
    return settings.min_sl_pct if override is None else float(override)


def _check_duplicate(signal: Signal):
    """Suppress a repeat of the same strategy/symbol/direction/entry inside the dedup window.

    For EXIT signals entry is always the synthesized 0.0, so the TP level stands in as the
    discriminator — otherwise TP1 and the TP1.5 that follows it would collide.

    STRATEGY is part of the key (2026-09-11). Without it an EXIT reduced to
    (SYMBOL, "EXIT", "TP1"), shared by every strategy holding that name — and
    BREAKINGTRADE / BREAKINGTRADE-WATCHLIST are built to hold the same symbol at the same
    time with the same TP math. Two simultaneous "TP1 HIT" alerts meant the second was
    dropped and that position never exited; it rode to the 14:45 time exit instead.
    """
    _cleanup_stale_entries()
    sig_key = (
        signal.strategy.upper(),
        signal.symbol,
        signal.direction.value,
        signal.tp_level or signal.entry,
    )
    if sig_key in _recent_signals:
        return ValidationResult(
            status=ValidationStatus.IGNORED,
            reason=f"Duplicate signal within {settings.duplicate_window_seconds}s",
        )
    _recent_signals[sig_key] = time.time()
    return None


def forget_duplicate(signal: Signal) -> None:
    """Drop the duplicate-window key a validated signal left behind (outbox entry or exit retry only).

    The key shape must match _check_duplicate. A full exit whose handler raised before any order
    left its key here, and the retry would be answered IGNORED. Nothing on the listener path calls
    this, and it does not change how _check_duplicate decides.
    """
    _recent_signals.pop(
        (
            signal.strategy.upper(),
            signal.symbol,
            signal.direction.value,
            signal.tp_level or signal.entry,
        ),
        None,
    )


# Order matters: blacklist before the EXIT short path, duplicate last (it records state).
_CHECKS = (
    _check_blacklist,
    _check_exit_shortpath,
    _check_prices_positive,
    _check_price_ordering,
    _check_reward_risk,
    _check_sl_distance,
    _check_duplicate,
)
