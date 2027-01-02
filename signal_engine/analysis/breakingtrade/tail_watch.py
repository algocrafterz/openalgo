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
           engine applies both again, with the rest of its gates. Optional profile keys add
           poller-only skips: skip_buy_openings (buy tails on listed openings) and
           max_entry_adverse_r (live quote already that many planned R toward TP1).

STATE. The one-decision-per-stock rule lives in the outbox table (alerts.tail_decided_today):
a queued 'trade_signal_tail' row or a 'tail_skip' row for the symbol today. It survives a poller
restart. A tail that is not yet closed, or whose bars are not complete yet, is deferred and
consumes nothing.

NOT TRADED PAGE. Every skip is also written to signal_engine/data/trades.db as a DECLINED row
(db.save_declined, stage "tail_watch", strategy BREAKINGTRADE-TAIL, once per stock and day), the
same row the engine writes for its own refusals, so /logs/not-traded lists it. A closed tail that
is deferred (vendor stamp or bars not past the close) leaves one 'tail_deferred' outbox row; if it
is still undecided at the 12:00 cutoff it is skipped as expired. Neither changes what is traded.

NO TELEGRAM. The signal is an outbox row (alerts.record) that the engine's drain trades after
checking the intraday-breakingtrade-tail-<phase> channel entry, which has no Telegram id.
"""

from __future__ import annotations

import re
import time as _time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from signal_engine.analysis.breakingtrade import alerts, table_freshness, tail_decisions, trigger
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
        from signal_engine.common.config import settings

        profile = dict(settings.strategy_profiles.get(STRATEGY, {}) or {})
    except Exception:  # noqa: BLE001 - the defaults below are the shipped values
        profile = {}
    return {key: float(profile.get(key, value)) for key, value in _DEFAULT_PROFILE.items()}


def _skip_buy_openings() -> frozenset:
    """Canonical opening categories whose BUY tails are skipped (profile skip_buy_openings).

    Empty when the key is absent or empty, and on any config trouble: no skip is the unchanged
    behaviour, so a failure here can never block a trade the strategy would otherwise take.
    """
    try:
        from signal_engine.common.config import settings, skip_buy_openings_for

        return skip_buy_openings_for(settings, STRATEGY)
    except Exception:  # noqa: BLE001
        return frozenset()


def _max_entry_adverse_r() -> float | None:
    """The profile's max_entry_adverse_r (planned R), or None when off.

    None when the key is absent and on any config trouble: no skip is the unchanged behaviour,
    so a failure here can never block a trade the strategy would otherwise take.
    """
    try:
        from signal_engine.common.config import max_entry_adverse_r_for, settings

        return max_entry_adverse_r_for(settings, STRATEGY)
    except Exception:  # noqa: BLE001
        return None


#: Float slack for the stale-price boundary: (275.15 - 274.75) / 0.80 is 0.49999999999996 in
#: binary, and a quote exactly at the cap must be skipped.
_ADVERSE_EPS = 1e-9


def entry_adverse_r(side: str, entry, stop, quote) -> float | None:
    """How far the quote already is from the plan entry toward TP1, in planned R.

    Positive = adverse (a buy quoted above its entry, a sell below), negative = better than
    the plan. None when any input is missing or the planned risk is not positive.
    """
    entry, stop, quote = _price(entry), _price(stop), _price(quote)
    if entry is None or stop is None or quote is None:
        return None
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    sign = 1.0 if side == "buy" else -1.0
    return sign * (quote - entry) / risk


def _frame_openings(frame) -> dict:
    """{symbol: canonical opening} from the frame's `opening` column (first row per symbol).

    The vendor value (gapUp) and the poll_data normalised form (gap_up) both map to one
    category (config.canonical_opening). A row with no or an unknown opening is left out.
    """
    out: dict = {}
    try:
        from signal_engine.common.config import canonical_opening

        if "opening" not in frame.columns:
            return out
        for symbol, value in zip(frame["symbol"], frame["opening"], strict=False):
            category = canonical_opening(value)
            if category and str(symbol) not in out:
                out[str(symbol)] = category
    except Exception:  # noqa: BLE001
        return {}
    return out


def _in_band(price, profile: dict) -> bool:
    lo, hi = profile["min_entry_price"], profile["max_entry_price"]
    return (lo <= 0 or price >= lo) and (hi <= 0 or price <= hi)


def _skip(
    symbol: str,
    pick: TailPick,
    reason: str,
    now: datetime | None = None,
    entry=None,
    sl=None,
    tp=None,
    ctx: dict | None = None,
) -> None:
    """Record the day's decision for a stock that is not traded. Recorded only, never sent.

    Also written to trades.db as a DECLINED row (record_not_traded), which is what the Not
    Traded page (/logs/not-traded) lists for every strategy.
    """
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
    record_not_traded(symbol, pick.side, pick.letter, reason, now, entry, sl, tp, raw=text)
    # Data capture, strictly after the outbox and Not Traded writes; never raises.
    _log_decision("skipped", symbol, pick, reason, now, entry, sl, tp, ctx)


def _log_decision(decision, symbol, pick, reason, now, entry=None, sl=None, tp=None, ctx=None):
    """One tail_decisions row (data capture only). Swallows every error, returns nothing."""
    try:
        info = dict(ctx or {})
        profile = _profile()
        price = _price(info.get("price"))
        if price is not None:
            info["price_in_band"] = int(_in_band(price, profile))
        plan_entry = _price(entry)
        if plan_entry is not None:
            info["entry_in_band"] = int(_in_band(plan_entry, profile))
        tail_decisions.record(
            (now or datetime.now()).strftime("%Y-%m-%d"),
            symbol,
            pick.letter,
            pick.side,
            decision,
            reason,
            entry=entry,
            sl=sl,
            tp=tp,
            vendor_at=info.get("vendor_at"),
            wall_at=now,
            context=info,
        )
    except Exception as exc:  # noqa: BLE001
        try:
            print(f"  tail: decision log for {symbol} failed: {type(exc).__name__}: {exc}")
        except Exception:  # noqa: BLE001
            pass


#: Stage written on the trades.db DECLINED row of a poller-side skip ("[tail_watch] ...").
NOT_TRADED_STAGE = "tail_watch"


def _price(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None  # NaN -> None


def _trade_mode() -> str:
    """"analyze" or "live" for the DECLINED row: the same phase the tail channel is chosen by."""
    try:
        return alerts._current_phase()
    except Exception:  # noqa: BLE001 - bookkeeping only; db.save_declined stamps its default
        return ""


def record_not_traded(
    symbol: str,
    side: str,
    letter: str,
    reason: str,
    when: datetime | None = None,
    entry=None,
    sl=None,
    tp=None,
    raw: str = "",
    trade_mode: str | None = None,
) -> bool:
    """Write one not-traded BREAKINGTRADE-TAIL decision to trades.db as a DECLINED row.

    The same row db.save_declined() writes for every engine refusal, with the message
    "[tail_watch] TPO <letter> <side> tail: <reason>", so the Not Traded page lists it next to
    the other strategies. Written once per symbol and day (the strategy decides a stock once a
    day), so a repeated poll or a re-run backfill adds nothing. Returns True when a row was
    written. Never raises: it is bookkeeping and must not stop the poll.
    """
    try:
        from signal_engine.engine import db
        from signal_engine.engine.models import Direction, Signal
        from signal_engine.common.timeutils import IST

        when = when or datetime.now(IST).replace(tzinfo=None)
        if db.has_declined(STRATEGY, symbol, when.strftime("%Y-%m-%d"), NOT_TRADED_STAGE):
            return False
        # model_construct: a skip may have no plan, so the stop and target can be unknown
        # (NULL, shown as "-"); Signal itself requires numbers there.
        signal = Signal.model_construct(
            strategy=STRATEGY,
            direction=Direction.LONG if side == "buy" else Direction.SHORT,
            symbol=symbol,
            entry=_price(entry),
            sl=_price(sl),
            tp=_price(tp),
            exchange="NSE",
            product="MIS",
            time=when.strftime("%H:%M"),
            sig_id=None,
            context={"source": "tail_watch", "tpo": letter, "tail_side": side},
            raw_message=raw,
            received_at=when,
        )
        db.save_declined(
            signal,
            NOT_TRADED_STAGE,
            f"TPO {letter} {side} tail: {reason}",
            trade_mode=trade_mode or _trade_mode(),
        )
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"  tail: not-traded row for {symbol} not written: {type(exc).__name__}: {exc}")
        return False


def _defer(
    symbol: str, pick: TailPick, why: str, day: str, now: datetime | None = None,
    ctx: dict | None = None,
) -> None:
    """Note a closed tail that cannot be decided on this poll. Consumes nothing.

    One tail_deferred outbox row per stock and day (never sent), so a deferral that is still
    undecided at the entry cutoff can be recorded as not traded (expire_deferred), also after a
    poller restart.
    """
    print(f"  tail: {symbol} TPO {pick.letter} deferred, {why}")
    try:
        if alerts.tail_deferral_today(symbol, day) is None:
            alerts.record(
                alerts.TAIL_DEFERRED_KIND,
                f"{STRATEGY} DEFER {symbol} {pick.side} tail TPO {pick.letter}: {why[:160]}",
                symbol=symbol,
                direction="up" if pick.side == "buy" else "down",
                scan=f"{SCAN_NAME} {pick.letter}",
                strategy=STRATEGY,
                deliver=False,
            )
    except Exception as exc:  # noqa: BLE001 - bookkeeping only
        print(f"  tail: deferral of {symbol} not recorded: {type(exc).__name__}: {exc}")
    # Data capture, after the outbox write (the first deferral of the day wins; never raises).
    _log_decision("deferred", symbol, pick, why, now or datetime.fromisoformat(day), ctx=ctx)


_DEFER_TEXT = re.compile(r"DEFER \S+ (buy|sell) tail TPO ([A-Z]): (.*)$", re.S)


def _deferred_why(symbol: str, day: str) -> str | None:
    try:
        message = alerts.tail_deferral_today(symbol, day)
    except Exception:  # noqa: BLE001
        return None
    found = _DEFER_TEXT.search(message or "")
    return found.group(3).strip() if found else None


def expire_deferred(now: datetime, prices: dict | None = None) -> int:
    """Skip every tail deferred today that was never decided, once the entry cutoff has passed.

    Changes no trading: no entry is queued at or after ENTRY_CUTOFF anyway. It only turns a
    silent expiry into a tail_skip row and a Not Traded row. Returns how many were recorded.
    """
    day = now.strftime("%Y-%m-%d")
    done = 0
    for symbol, message in alerts.tail_deferred_undecided(day):
        found = _DEFER_TEXT.search(message or "")
        if not found:
            continue
        side, letter, why = found.group(1), found.group(2), found.group(3).strip()
        pick = TailPick(side, letter, (letter,))
        reason = (
            f"expired: deferred ({why}) and not decided before the "
            f"{ENTRY_CUTOFF:%H:%M} entry cutoff"
        )
        _skip(symbol, pick, reason, now, entry=(prices or {}).get(symbol))
        done += 1
    return done


def _frame_prices(frame) -> dict:
    """{symbol: price} from a market-profile frame, or {}."""
    try:
        return {str(s): _price(p) for s, p in zip(frame["symbol"], frame["price"], strict=False)}
    except Exception:  # noqa: BLE001 - no frame or no price column
        return {}


NO_QUOTE = "no live quote"


@dataclass(frozen=True)
class _Check:
    """What the bars and quote checks decided for one symbol (computed off the main thread)."""

    kind: str  # "defer" | "skip" | "plan"
    why: str = ""
    plan: object = None
    ltp: float | None = None
    entry: float | None = None
    sl: float | None = None
    tp: float | None = None


def _live_quote(symbol: str, attempts: int, pause: float) -> float | None:
    """The live quote, retried up to `attempts` times. None when none came back."""
    from signal_engine.analysis.breakingtrade import eod_summary

    for attempt in range(attempts):
        ltp = eod_summary.fetch_ltp(symbol)
        if ltp is not None and ltp > 0:
            return ltp
        if attempt < attempts - 1 and pause > 0:
            _time.sleep(pause)
    return None


def _check_symbol(symbol: str, pick: TailPick, now: datetime, profile: dict, cfg) -> _Check:
    """Bars, plan and live-quote checks for one symbol. Touches no database, prints nothing, so
    several can run at once; the caller records the outcome."""
    from signal_engine.analysis.breakingtrade import validate

    try:
        bars = validate.fetch_bars(symbol, now)
    except Exception as exc:  # noqa: BLE001 - no bars yet: defer, do not consume
        return _Check("defer", f"bars unavailable: {exc}")
    ohlc = trigger.tpo_ohlc(bars, pick.letter)
    if ohlc is None:
        return _Check("defer", "TPO bars not complete yet")
    # The stop checks come before the quote in plan_trade_tail, so a plan that fails them is
    # settled without a quote request. Only a plan that needs the quote asks for one.
    plan, reason = trigger.plan_trade_tail(
        symbol, pick.side, pick.letter, ohlc, None, now, profile["min_sl_pct"]
    )
    ltp = None
    if plan is None and reason == NO_QUOTE:
        ltp = _live_quote(symbol, cfg.tail_quote_attempts, cfg.tail_quote_retry_seconds)
        if ltp is None:
            # A missing quote is not a reason to give the stock up: it stays undecided and the
            # next burst poll asks again, inside the late window.
            return _Check("defer", f"{NO_QUOTE} after {cfg.tail_quote_attempts} attempts")
        plan, reason = trigger.plan_trade_tail(
            symbol, pick.side, pick.letter, ohlc, ltp, now, profile["min_sl_pct"]
        )
    if plan is None:
        stop = ohlc.low if pick.side == "buy" else ohlc.high
        target = ohlc.close + (ohlc.close - stop)
        return _Check("skip", reason, entry=ohlc.close, sl=stop, tp=target)
    return _Check("plan", plan=plan, ltp=ltp)


def _run_checks(candidates: list, now: datetime, profile: dict, cfg) -> list:
    """_check_symbol for every candidate, at most cfg.tail_check_concurrency at a time, results
    in candidate order."""

    def one(item) -> _Check:
        symbol, pick, _quote = item
        try:
            return _check_symbol(symbol, pick, now, profile, cfg)
        except Exception as exc:  # noqa: BLE001 - one symbol's failure must not drop the burst
            return _Check("defer", f"check failed: {type(exc).__name__}: {exc}")

    if len(candidates) <= 1 or cfg.tail_check_concurrency <= 1:
        return [one(item) for item in candidates]
    workers = min(cfg.tail_check_concurrency, len(candidates))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tail-check") as pool:
        return list(pool.map(one, candidates))


def emit(frame, captured_at: datetime, now: datetime) -> int:
    """Queue a BREAKINGTRADE-TAIL entry for every stock whose first B-E tail just closed.

    `frame` is the market-profile snapshot (needs symbol, price, tail_tpo), `captured_at` the
    vendor's timestamp for it (its first row), `now` the IST wall clock. Whether the vendor data
    is past the TPO close is judged on each row's OWN time (table_freshness), because the vendor
    refreshes rows progressively; `captured_at` is used only for a frame with no row times.
    The bars and quote checks of one burst run concurrently (breakingtrade_latency.
    tail_check_concurrency); every decision is then recorded in frame order. Returns how many
    entries were queued.
    """
    if now.time() >= ENTRY_CUTOFF:
        # No entry any more. A tail deferred earlier and never decided is recorded as expired
        # (not traded); nothing else happens after the cutoff.
        if alerts.tail_enabled():
            expire_deferred(now, _frame_prices(frame))
        return 0
    if frame is None or "tail_tpo" not in getattr(frame, "columns", []):
        return 0
    if not FIRST_DECISION <= now.time():
        return 0
    if not alerts.tail_enabled():
        return 0

    from signal_engine.common import latency_config

    cfg = latency_config.get()
    profile = _profile()
    day = now.strftime("%Y-%m-%d")
    sent = 0
    prices = frame["price"] if "price" in frame.columns else [None] * len(frame)
    times = table_freshness.row_times(frame)
    candidates = []  # (symbol, pick, quote) that need the bars and quote checks
    seen: set = set()
    skip_openings = _skip_buy_openings()
    openings = _frame_openings(frame) if skip_openings else {}
    max_adverse = _max_entry_adverse_r()
    try:
        contexts = tail_decisions.frame_context(frame)  # data capture only
    except Exception:  # noqa: BLE001
        contexts = {}
    vendor_at: dict = {}

    def _ctx(symbol: str) -> dict:
        return {**contexts.get(symbol, {}), "vendor_at": vendor_at.get(symbol)}

    for index, (symbol, price, tail_tpo) in enumerate(
        zip(frame["symbol"], prices, frame["tail_tpo"], strict=False)
    ):
        pick = first_tail(parse_tail_tpo(tail_tpo))
        if pick is None:
            continue
        end = tpo_end(pick.letter, now)
        if now < end:
            continue  # still forming: not consumed, looked at again after the close
        symbol = str(symbol)
        if symbol in seen or alerts.tail_decided_today(symbol, day):
            continue
        seen.add(symbol)
        row_at = captured_at if times is None else times[index]
        vendor_at[symbol] = row_at
        if row_at is None or row_at < end:
            # Closed by the wall clock, but this row's vendor data predates the close: not
            # consumed, looked at again on the next poll.
            _defer(symbol, pick, "vendor data not yet past the TPO close", day, now, _ctx(symbol))
            continue
        quote = _price(price)
        if pick.skip_reason:
            _skip(symbol, pick, pick.skip_reason, now, entry=quote, ctx=_ctx(symbol))
            continue
        if now - end > timedelta(minutes=TAIL_MAX_DELAY_MIN):
            late = (now - end).total_seconds() / 60
            why = _deferred_why(symbol, day)
            reason = f"late: seen {late:.0f} min after the TPO close"
            if why:
                reason += f" (deferred earlier: {why})"
            _skip(symbol, pick, reason, now, entry=quote, ctx=_ctx(symbol))
            continue
        if quote is not None and not _in_band(quote, profile):
            _skip(
                symbol, pick, f"price {quote:g} outside the band", now, entry=quote,
                ctx=_ctx(symbol),
            )
            continue
        candidates.append((symbol, pick, quote))

    for (symbol, pick, _quote), check in zip(
        candidates, _run_checks(candidates, now, profile, cfg), strict=True
    ):
        if check.kind == "defer":
            _defer(symbol, pick, check.why, day, now, _ctx(symbol))
            continue
        if check.kind == "skip":
            _skip(
                symbol, pick, check.why, now, entry=check.entry, sl=check.sl, tp=check.tp,
                ctx=_ctx(symbol),
            )
            continue
        plan = check.plan
        if not _in_band(plan.entry, profile):
            _skip(
                symbol, pick, f"entry {plan.entry:g} outside the band", now,
                entry=plan.entry, sl=plan.stop, tp=plan.targets[0], ctx=_ctx(symbol),
            )
            continue
        # Config-driven (profile skip_buy_openings): decided on the finished plan, so the skip
        # row carries entry, stop and target and tail_decisions.fill_results can later score it.
        if pick.side == "buy" and openings.get(symbol) in skip_openings:
            _skip(
                symbol, pick, f"opening {openings[symbol]} excluded for buy tails", now,
                entry=plan.entry, sl=plan.stop, tp=plan.targets[0], ctx=_ctx(symbol),
            )
            continue
        # Config-driven (profile max_entry_adverse_r): a quote already this far toward TP1
        # means the vendor -> poller delay ate the trade; the engine's bad-fill guard would
        # close most such fills at once, paying two legs of charges for nothing.
        adverse = entry_adverse_r(pick.side, plan.entry, plan.stop, plan.ltp)
        if (
            max_adverse is not None
            and adverse is not None
            and adverse >= max_adverse - _ADVERSE_EPS
        ):
            _skip(
                symbol, pick,
                f"price {plan.ltp:g} already {adverse:.2f}R toward TP1 from entry "
                f"{plan.entry:g} (max {max_adverse:g}R)",
                now, entry=plan.entry, sl=plan.stop, tp=plan.targets[0], ctx=_ctx(symbol),
            )
            continue
        if alerts.alert_trade_signal(plan, strategy=STRATEGY, scan_name=SCAN_NAME, kind=KIND):
            sent += 1
            print(
                f"  tail: queued {STRATEGY} {'LONG' if plan.direction == 'up' else 'SHORT'} "
                f"{symbol} TPO {pick.letter} entry {plan.entry} SL {plan.stop} "
                f"TP {plan.targets[0]} ltp {plan.ltp}"
            )
            # Data capture, after the outbox row is written; never raises.
            _log_decision(
                "queued", symbol, pick, "queued as trade_signal_tail", now,
                plan.entry, plan.stop, plan.targets[0], _ctx(symbol),
            )
        else:
            _log_decision(
                "skipped", symbol, pick, "signal not queued (outbox write refused it)", now,
                plan.entry, plan.stop, plan.targets[0], _ctx(symbol),
            )
    return sent


_SKIP_TEXT = re.compile(r"SKIP (\S+) (buy|sell) tail TPO ([A-Z]): (.*)$", re.S)
_SKIP_PRICE = re.compile(r"^(?:price|entry) ([\d.]+) outside the band")


def backfill_not_traded(day: str, trade_mode: str, write: bool = False) -> list:
    """Copy `day`'s tail_skip outbox rows into trades.db as Not Traded rows (one-off backfill).

    For skips recorded before record_not_traded existed. Dry run unless `write`; idempotent
    either way (record_not_traded writes a stock once per day). `trade_mode` ("analyze" or
    "live") is stamped on every row, because the outbox row does not store it. Returns
    [(created_at, symbol, side, letter, reason, written)].
    """
    with alerts._connect() as conn:
        rows = conn.execute(
            "SELECT created_at, message FROM outbox WHERE strategy = ? AND kind = ? "
            "AND date(created_at) = ? ORDER BY rowid",
            (STRATEGY, SKIP_KIND, day),
        ).fetchall()
    out = []
    for created_at, message in rows:
        found = _SKIP_TEXT.search(message or "")
        if not found:
            continue
        symbol, side, letter, reason = (g.strip() for g in found.groups())
        price = _SKIP_PRICE.search(reason)
        written = False
        if write:
            written = record_not_traded(
                symbol, side, letter, reason, datetime.fromisoformat(created_at),
                entry=float(price.group(1)) if price else None, raw=message,
                trade_mode=trade_mode,
            )
        out.append((created_at, symbol, side, letter, reason, written))
    return out
