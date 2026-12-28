"""BREAKINGTRADE-TAIL: trade the first TPO tail of the day, as its TPO period closes.

THE RULES (owner, 2026-12-29)

  Tails    Only a Buy/Sell Tail the vendor marks on TPO letter B, C, D or E. A and F-L are
           ignored, so "Buy Tail [A]  Sell Tail [D]" trades only the D sell tail. A tail
           spanning two periods ("[B,C]") is skipped, and so is a buy and a sell tail on the same
           letter. The first B-E tail of the day decides the stock: one trade per stock per
           day, and a skipped first tail consumes the stock too.
  Timing   B 09:45-10:15, C 10:15-10:45, D 10:45-11:15, E 11:15-11:45 IST. A tail is acted on
           only once its period has closed (by the wall clock AND the vendor's own timestamp);
           seen during its own period it is left alone and looked at again on the next poll.
           Seen more than TAIL_MAX_DELAY_MIN after the close it is skipped as late. No entry at
           or after 12:00.
  Entry    MIS, market order, queued as soon as the closed tail is seen. The plan's entry is the
           TPO close (the close of the period's last 5-minute bar). The live quote is only a
           sanity check that price has not already passed the stop or the target.
  Levels   LONG: SL = TPO low, TP1 = entry + (close - low). SHORT: SL = TPO high,
           TP1 = entry - (high - close). TP1 exits 100% (tp_watch).
  Filters  Price band and minimum stop distance from strategy_profiles.BREAKINGTRADE-TAIL. The
           engine applies both again, with the rest of its gates.

STATE. The one-decision-per-stock rule lives in the alerts table (alerts.tail_decided_today):
a queued 'trade_signal_tail' row or a 'tail_skip' row for the symbol today. It survives a poller
restart. A tail that is not yet closed, or whose bars are not complete yet, is deferred and
consumes nothing.

NO TELEGRAM. The signal is an outbox row (alerts.record) that the engine's drain trades after
checking the intraday-breakingtrade-tail-<phase> channel entry, which has no Telegram id.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta

from signal_engine.analysis.breakingtrade import alerts, trigger
from signal_engine.analysis.breakingtrade.extractor import parse_tail_tpo

STRATEGY = "BREAKINGTRADE-TAIL"
KIND = "trade_signal_tail"
SKIP_KIND = "tail_skip"
SCAN_NAME = "TPO Tail"

#: Letters in session order. Anything else (A, F-L) is ignored.
TAIL_LETTERS = tuple(trigger.TPO_WINDOWS)
#: Minutes after a TPO's close within which its tail may still be entered. Covers the first poll
#: after each close including its retries, and B's 10:20 poll; never the next 16-minute poll.
TAIL_MAX_DELAY_MIN = 8
#: Nothing is decided before B can have closed, and no entry is queued at or after the cutoff.
FIRST_DECISION = time(10, 15)
ENTRY_CUTOFF = time(12, 0)

#: Used only when the strategy profile is missing (a test settings stand-in); config.yaml sets them.
_DEFAULT_PROFILE = {"min_entry_price": 250.0, "max_entry_price": 10000.0, "min_sl_pct": 0.0025}


@dataclass(frozen=True)
class TailPick:
    side: str  # "buy" | "sell"
    letter: str
    letters: tuple
    skip_reason: str | None = None


def first_tail(tails: list) -> TailPick | None:
    """The earliest B-E tail in a parsed tail list, or None when there is none.

    Returns a pick with skip_reason set when that earliest tail may not be traded: it spans
    more than one letter, or a buy and a sell tail share the letter.
    """
    entries = []
    for side, letters in tails:
        in_scope = [x for x in letters if x in TAIL_LETTERS]
        if not in_scope:
            continue
        earliest = min(in_scope, key=TAIL_LETTERS.index)
        entries.append((TAIL_LETTERS.index(earliest), side, tuple(letters), earliest))
    if not entries:
        return None
    entries.sort(key=lambda e: e[0])
    rank, side, letters, letter = entries[0]
    sides = {e[1] for e in entries if e[0] == rank}
    if len(sides) > 1:
        return TailPick(side, letter, letters, f"buy and sell tail both on TPO {letter}")
    if len(letters) > 1:
        return TailPick(side, letter, letters, f"multi-letter tail [{','.join(letters)}]")
    return TailPick(side, letter, letters)


def tpo_end(letter: str, day: datetime) -> datetime:
    """The close of TPO `letter` on `day`, naive IST."""
    return datetime.combine(day.date(), trigger.TPO_WINDOWS[letter][1])


def _profile() -> dict:
    try:
        from signal_engine.config import settings

        profile = dict(settings.strategy_profiles.get(STRATEGY, {}) or {})
    except Exception:  # noqa: BLE001 - the defaults below are the shipped values
        profile = {}
    return {key: float(profile.get(key, value)) for key, value in _DEFAULT_PROFILE.items()}


def _in_band(price, profile: dict) -> bool:
    lo, hi = profile["min_entry_price"], profile["max_entry_price"]
    return (lo <= 0 or price >= lo) and (hi <= 0 or price <= hi)


def _skip(symbol: str, pick: TailPick, reason: str) -> None:
    """Record the day's decision for a stock that is not traded. Recorded only, never sent."""
    text = f"{STRATEGY} SKIP {symbol} {pick.side} tail TPO {pick.letter}: {reason}"
    print(f"  tail: {text}")
    alerts.record(
        SKIP_KIND,
        text,
        symbol=symbol,
        direction="up" if pick.side == "buy" else "down",
        scan=f"{SCAN_NAME} {pick.letter}",
        strategy=STRATEGY,
        deliver=False,
    )


def emit(frame, captured_at: datetime, now: datetime) -> int:
    """Queue a BREAKINGTRADE-TAIL entry for every stock whose first B-E tail just closed.

    `frame` is the market-profile snapshot (needs symbol, price, tail_tpo), `captured_at` the
    vendor's timestamp for it, `now` the IST wall clock. Returns how many entries were queued.
    """
    if frame is None or "tail_tpo" not in getattr(frame, "columns", []):
        return 0
    if not FIRST_DECISION <= now.time() < ENTRY_CUTOFF:
        return 0
    if not alerts.tail_enabled():
        return 0

    from signal_engine.analysis.breakingtrade import eod_summary, validate

    profile = _profile()
    day = now.strftime("%Y-%m-%d")
    sent = 0
    prices = frame["price"] if "price" in frame.columns else [None] * len(frame)
    for symbol, price, tail_tpo in zip(frame["symbol"], prices, frame["tail_tpo"], strict=False):
        pick = first_tail(parse_tail_tpo(tail_tpo))
        if pick is None:
            continue
        end = tpo_end(pick.letter, now)
        if now < end or captured_at < end:
            continue  # still forming: not consumed, looked at again after the close
        symbol = str(symbol)
        if alerts.tail_decided_today(symbol, day):
            continue
        if pick.skip_reason:
            _skip(symbol, pick, pick.skip_reason)
            continue
        if now - end > timedelta(minutes=TAIL_MAX_DELAY_MIN):
            late = (now - end).total_seconds() / 60
            _skip(symbol, pick, f"late: seen {late:.0f} min after the TPO close")
            continue
        if price is not None and price == price and not _in_band(float(price), profile):
            _skip(symbol, pick, f"price {float(price):g} outside the band")
            continue

        try:
            bars = validate.fetch_bars(symbol, now)
        except Exception as exc:  # noqa: BLE001 - no bars yet: defer, do not consume
            print(f"  tail: {symbol} TPO {pick.letter} deferred, bars unavailable: {exc}")
            continue
        ohlc = trigger.tpo_ohlc(bars, pick.letter)
        if ohlc is None:
            print(f"  tail: {symbol} TPO {pick.letter} deferred, TPO bars not complete yet")
            continue

        ltp = eod_summary.fetch_ltp(symbol)
        plan, reason = trigger.plan_trade_tail(
            symbol, pick.side, pick.letter, ohlc, ltp, now, profile["min_sl_pct"]
        )
        if plan is None:
            _skip(symbol, pick, reason)
            continue
        if not _in_band(plan.entry, profile):
            _skip(symbol, pick, f"entry {plan.entry:g} outside the band")
            continue
        if alerts.alert_trade_signal(plan, strategy=STRATEGY, scan_name=SCAN_NAME, kind=KIND):
            sent += 1
            print(
                f"  tail: queued {STRATEGY} {'LONG' if plan.direction == 'up' else 'SHORT'} "
                f"{symbol} TPO {pick.letter} entry {plan.entry} SL {plan.stop} "
                f"TP {plan.targets[0]} ltp {ltp}"
            )
    return sent
