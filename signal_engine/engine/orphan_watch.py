"""Alert-only orphan detection and entry-hold escalation.

NOTHING HERE PLACES OR CANCELS AN ORDER. It reads the order book and the position book, compares
them with what the engine tracks and holds, and logs CRITICAL (its alert channel; the one outgoing Telegram message is the hold alert in
hold_telegram.py, owner decision 2027-01-02). Adoption of a fill stays disabled
(order_reconcile.LATE_ADOPTION_ENABLED): the owner rule is that only the operator releases a hold.

2026-12-30: a timed-out ATHERENERG tail entry and a LAURUSLABS entry filled at the broker, the
sweep matched both as definite fills, and nothing protected or closed them until the broker's own
square-off. Two checks close the gap:

1. Orphan detector (OrphanDetector). Per (symbol, exchange): broker net position (position book)
   against the sum of tracked legs plus held entries. The position book has NO strategy tag, so a
   surplus is ATTRIBUTED only from order-book fills that carry a strategy tag: per strategy, the
   tagged net of completed fills (BUY +, SELL -) minus its tracked and held quantity, in the same
   direction as the surplus. A surplus with no such evidence is reported as UNATTRIBUTED. A tagged
   surplus the broker position does not confirm (flat, or already covered) is never alerted.
2. Hold escalation (hold_escalation). An ENTRY hold whose book evidence shows a definite completed
   fill, or that is older than a configured age, is alerted with the true evidence state, the fact
   that no stop exists and the exact operator command; repeated at a configured interval.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

from loguru import logger

from signal_engine.engine.order_reconcile import _COMPLETE, read_filled_quantity

# What an entry hold's book evidence says, worst first. The words are what the operator reads.
COMPLETE = "COMPLETE"
PARTIAL = "PARTIAL"
WORKING = "WORKING"
AMBIGUOUS = "AMBIGUOUS"
NONE = "NONE"

_LABEL = re.compile(r"(?:^|, )(\w+)=")


def evidence_verdict(evidence: str) -> str:
    """The true state of a hold's order-book evidence (main._match_evidence format).

    COMPLETE: a definite completed row (stamped at or after the send, same side, size and tag).
    PARTIAL: a dead row that shows a filled quantity. WORKING: an order still in flight.
    AMBIGUOUS: only rows whose stamp neither proves nor rules them out. NONE: nothing matched,
    the book was empty or the book could not be read.
    """
    labels = set(_LABEL.findall(evidence or ""))
    if "complete" in labels:
        return COMPLETE
    if "partial_fill" in labels:
        return PARTIAL
    if "working" in labels:
        return WORKING
    if labels & {"ambiguous", "dead_unreadable_fill", "dead_zero_ambiguous"}:
        return AMBIGUOUS
    return NONE


def evidence_sentence(verdict: str) -> str:
    """What the broker order book actually showed, in words that cannot mislead."""
    return {
        COMPLETE: "the broker order book shows a COMPLETED order that matches it (a definite fill)",
        PARTIAL: "the broker order book shows a dead order with a filled quantity (a partial fill)",
        WORKING: "the broker order book shows a matching order still working",
        AMBIGUOUS: "the broker order book shows a possible match it cannot prove or rule out",
        NONE: "the broker order book shows no matching order, or could not be read",
    }[verdict]


def close_side(entry_side: str) -> str:
    return "SELL" if str(entry_side).upper() == "BUY" else "BUY"


def operator_command(row_id, symbol: str, exchange: str, quantity) -> str:
    """The exact command that resolves a hold (after the operator has read the broker)."""
    return (
        f"python -m signal_engine.intake.ingest_outbox --resolve-entry {row_id} --symbol {symbol} "
        f"--exchange {exchange} --order-id <BROKER_ORDER_ID or NONE> --status <complete|cancelled|"
        f"rejected|expired> --filled-qty <N, at most {quantity}> --note \"<what you saw>\""
    )


def hold_message(hold, now: datetime, verdict: str) -> str:
    age_min = max(0.0, (now - hold.since).total_seconds() / 60.0)
    return (
        f"ENTRY HOLD ESCALATION: {hold.symbol} [{hold.strategy}] {hold.action} {hold.quantity} "
        f"exchange={hold.exchange} row_id={hold.row_id} age={age_min:.0f} min state={hold.state} "
        f"evidence={verdict}: {evidence_sentence(verdict)}. NO STOP EXISTS for it, it is not tracked "
        "and the time exit will not close it. Check the broker order book and position now. "
        f"Operator command: {operator_command(hold.row_id, hold.symbol, hold.exchange, hold.quantity)}"
    )


def _backoff_wait(cfg, sent: int) -> float:
    """Seconds to wait after the `sent`-th alert (sent >= 1) before the next one."""
    wait = cfg.re_alert_seconds * (cfg.re_alert_backoff ** (sent - 1))
    return min(wait, cfg.max_re_alert_seconds)


_hold_alerts: dict = {}  # (strategy, symbol, row_id) -> [first_at, last_at, count]


def reset_hold_escalation() -> None:
    _hold_alerts.clear()


def hold_escalation(hold, now: datetime, cfg, live_holds=None) -> str | None:
    """The escalation text for this hold if one is due now, else None. Pure apart from its throttle.

    Due when the evidence is a definite completed fill, or the hold is at least
    hold_escalation_age_minutes old; first at once, then every hold_re_alert_seconds. Entries of
    the throttle table for holds that no longer exist are dropped on each call.
    """
    if live_holds is not None:
        live = {(h.strategy, h.symbol, h.row_id) for h in live_holds}
        for key in [k for k in _hold_alerts if k not in live]:
            _hold_alerts.pop(key, None)
    verdict = evidence_verdict(getattr(hold, "evidence", ""))
    age_min = (now - hold.since).total_seconds() / 60.0
    if verdict != COMPLETE and age_min < cfg.hold_escalation_age_minutes:
        return None
    key = (hold.strategy, hold.symbol, hold.row_id)
    state = _hold_alerts.get(key)
    if state is not None and (now - state[1]).total_seconds() < cfg.hold_re_alert_seconds:
        return None
    if state is None:
        _hold_alerts[key] = [now, now, 1]
    else:
        state[1] = now
        state[2] += 1
    return hold_message(hold, now, verdict)


# ----------------------------------------------------------------------------------------------
# Orphan detector


@dataclass(frozen=True)
class Finding:
    symbol: str
    exchange: str
    kind: str  # "TAGGED" (attributed by tagged fills) | "UNATTRIBUTED"
    broker_net: int
    expected: int  # tracked legs plus held entries, signed
    surplus: int  # signed quantity at the broker that nothing tracks or holds
    strategies: tuple = ()
    order_ids: tuple = ()
    seen_for_seconds: float = 0.0

    def message(self) -> str:
        side = "LONG" if self.surplus > 0 else "SHORT"
        close = "SELL" if self.surplus > 0 else "BUY"
        if self.kind == "TAGGED":
            who = (
                f"attributed from strategy-tagged order-book fills to {', '.join(self.strategies)} "
                f"(orders {', '.join(self.order_ids) or '?'})"
            )
        else:
            who = (
                "NOT attributable: the position book has no strategy tag and no tagged order-book "
                "fill explains it (manual order, another source, or an untagged fill)"
            )
        return (
            f"ORPHAN POSITION {self.symbol} exchange={self.exchange}: broker net {self.broker_net}, "
            f"tracked plus held {self.expected}, untracked {side} {abs(self.surplus)}; {who}. It has "
            "NO STOP from this engine and the time exit will not close it. Verify at the broker "
            f"and, if it is not intended, close it by hand ({close} {abs(self.surplus)} {self.symbol}). "
            f"Seen for {self.seen_for_seconds:.0f} s. Alert only: nothing was sent or cancelled."
        )


@dataclass
class _Episode:
    first_seen: datetime
    checks: int = 0


@dataclass
class _Throttle:
    sent: int = 0
    last_at: datetime | None = None


def _signed(action: str, qty: int) -> int:
    return qty if str(action).upper() == "BUY" else -qty


def _to_int(raw) -> int | None:
    try:
        number = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if number != number or number != int(number):
        return None
    return int(number)


def tagged_fills(book: list, default_exchange: str) -> dict:
    """(strategy, symbol, exchange) -> (signed net of completed tagged fills, [order ids])."""
    out: dict = {}
    for row in book or []:
        if not isinstance(row, dict):
            continue
        tag = str(row.get("strategy") or "").strip().upper()
        if not tag:
            continue
        status = str(row.get("order_status") or row.get("status") or "").lower()
        if status not in _COMPLETE:
            continue
        action = str(row.get("action", "")).upper()
        if action not in ("BUY", "SELL"):
            continue
        qty = read_filled_quantity(row)
        if qty is None:
            qty = _to_int(row.get("quantity"))
        if not qty or qty <= 0:
            continue
        symbol = str(row.get("symbol", "")).upper()
        exchange = str(row.get("exchange") or default_exchange).upper()
        key = (tag, symbol, exchange)
        net, ids = out.get(key, (0, []))
        order_id = str(row.get("orderid") or row.get("order_id") or "")
        out[key] = (net + _signed(action, qty), ids + ([order_id] if order_id else []))
    return out


def broker_net(positionbook: list, default_exchange: str) -> dict:
    """(symbol, exchange) -> signed net quantity summed over products."""
    out: dict = {}
    for row in positionbook or []:
        if not isinstance(row, dict):
            continue
        qty = _to_int(row.get("quantity"))
        if qty is None:
            continue
        key = (str(row.get("symbol", "")).upper(), str(row.get("exchange") or default_exchange).upper())
        out[key] = out.get(key, 0) + qty
    return out


class OrphanDetector:
    """Stateful, in-memory detector. A restart loses its state: an orphan still present after a
    restart is alerted again once, which is the safe direction (the startup reconcile registers
    what the broker shows, so a position it tracked is not an orphan)."""

    def __init__(self, cfg, default_exchange: str = "NSE"):
        self.cfg = cfg
        self.default_exchange = default_exchange.upper()
        self._episodes: dict = {}
        self._throttle: dict = {}
        self._day: date | None = None

    def evaluate(
        self, *, orderbook, positionbook, tracked, holds, acknowledged, now: datetime
    ) -> list[Finding]:
        """Findings that are confirmed and due for an alert now. Pure apart from this detector's state.

        tracked: objects with symbol, strategy, exchange, direction (.value or name 'LONG'/'SHORT'),
        quantity. holds: order_reconcile.UncertainOrder-like (symbol, strategy, exchange, action,
        quantity). acknowledged: set of (SYMBOL, EXCHANGE) the operator or startup already declared.
        A None position book (unreadable) yields nothing: an orphan is never claimed without it.
        """
        if self._day != now.date():
            self._day = now.date()
            self._episodes.clear()
            self._throttle.clear()
        if positionbook is None:
            return []
        broker = broker_net(positionbook, self.default_exchange)
        tags = tagged_fills(orderbook or [], self.default_exchange)

        expected: dict = {}
        by_strategy: dict = {}
        for p in tracked:
            ex = (str(p.exchange or self.default_exchange).upper())
            sign = 1 if getattr(p.direction, "name", str(p.direction)).upper() == "LONG" else -1
            q = sign * int(p.quantity)
            expected[(p.symbol.upper(), ex)] = expected.get((p.symbol.upper(), ex), 0) + q
            skey = (p.strategy.upper(), p.symbol.upper(), ex)
            by_strategy[skey] = by_strategy.get(skey, 0) + q
        for h in holds:
            ex = str(h.exchange or self.default_exchange).upper()
            q = _signed(h.action, int(h.quantity))
            expected[(h.symbol.upper(), ex)] = expected.get((h.symbol.upper(), ex), 0) + q
            skey = (h.strategy.upper(), h.symbol.upper(), ex)
            by_strategy[skey] = by_strategy.get(skey, 0) + q

        due: list[Finding] = []
        seen_now = set()
        for key in sorted(set(broker) | set(expected)):
            net = broker.get(key, 0)
            exp = expected.get(key, 0)
            surplus = self._surplus(net, exp)
            if surplus == 0 or key in acknowledged:
                continue
            seen_now.add(key)
            strategies, ids, tagged_surplus = [], [], 0
            for (tag, sym, ex), (tnet, order_ids) in tags.items():
                if (sym, ex) != key:
                    continue
                excess = tnet - by_strategy.get((tag, sym, ex), 0)
                if excess != 0 and (excess > 0) == (surplus > 0):
                    strategies.append(tag)
                    ids.extend(order_ids)
                    tagged_surplus += excess
            kind = "TAGGED" if strategies else "UNATTRIBUTED"
            episode = self._episodes.setdefault(key, _Episode(first_seen=now))
            episode.checks += 1
            seen_for = (now - episode.first_seen).total_seconds()
            if episode.checks < self.cfg.confirm_checks or seen_for < self.cfg.min_age_seconds:
                continue
            if not self._alert_due(key, now):
                continue
            due.append(Finding(
                symbol=key[0], exchange=key[1], kind=kind, broker_net=net, expected=exp,
                surplus=surplus, strategies=tuple(sorted(set(strategies))),
                order_ids=tuple(ids), seen_for_seconds=seen_for,
            ))
        for key in [k for k in self._episodes if k not in seen_now]:
            del self._episodes[key]  # the mismatch cleared: the next one is a new episode
            self._throttle.pop(key, None)
            logger.info(f"Orphan check {key[0]} {key[1]}: broker position matches tracked and held again")
        return due

    @staticmethod
    def _surplus(net: int, expected: int) -> int:
        """Signed broker exposure that nothing tracks. Less at the broker than tracked is not an
        orphan (the tracker's own flatness proof owns that case)."""
        if net == expected:
            return 0
        if net == 0:
            return 0
        if expected == 0 or (net > 0) != (expected > 0):
            return net
        if abs(net) > abs(expected):
            return net - expected
        return 0

    def _alert_due(self, key, now: datetime) -> bool:
        t = self._throttle.setdefault(key, _Throttle())
        if t.sent >= self.cfg.max_alerts_per_symbol_per_day:
            return False
        if t.last_at is not None and (now - t.last_at).total_seconds() < _backoff_wait(self.cfg, t.sent):
            return False
        t.sent += 1
        t.last_at = now
        return True


def alert(finding: Finding) -> None:
    """The one alert path: CRITICAL, with the symbol in the log context."""
    with logger.contextualize(symbol=finding.symbol):
        logger.critical(finding.message())


@dataclass
class Sources:
    """What one detector pass reads. Injected so the pass can be tested without a broker."""

    fetch_orderbook: Callable  # async -> list | None
    fetch_positionbook: Callable  # async -> list | None
    tracked: Callable  # -> list of tracked positions (read AFTER the books)
    holds: Callable  # -> list of entry holds
    acknowledged: Callable  # -> set of (SYMBOL, EXCHANGE)
    now: Callable  # -> aware datetime


async def run_pass(detector: OrphanDetector, src: Sources) -> list[Finding]:
    """One read-only pass: read the books, then snapshot tracked and held, evaluate, alert."""
    book = await src.fetch_orderbook()
    positions = await src.fetch_positionbook()
    findings = detector.evaluate(
        orderbook=book if isinstance(book, list) else [],
        positionbook=positions,
        tracked=src.tracked(),
        holds=src.holds(),
        acknowledged=src.acknowledged(),
        now=src.now(),
    )
    for f in findings:
        alert(f)
    return findings
