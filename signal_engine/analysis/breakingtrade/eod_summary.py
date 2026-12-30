"""End-of-day scorecard: what actually happened to today's calls. Recorded, not posted.

WHY THIS EXISTS

A watchlist notice is a claim about the future ("this looks worth watching"), sent the moment
it fires and never revisited. Nothing currently closes the loop - a trader has to remember
every symbol flagged that day and go check prices themselves to know whether the calls were any
good, and nothing is left behind for later analysis beyond the raw outbox table. This records one
message per day in the outbox table (kind eod_summary), after the close, scoring every call against what the stock actually did -
purely informational, exactly like the watchlist notices themselves. It never places, closes or
implies a trade.

The intraday watchlist scorecard: "if a trader had acted on every notice at the price it fired,
where would they be now?" - entry is the price at the moment each symbol was first flagged, exit
is the same-day closing read. Scored purely on direction (did the move go the called way), since
most of these were never real trades - see alerts.py's docstring on WATCHLIST vs trade_signal.

fetch_ltp() is also the shared best-effort quote helper used by tp_watch and tail_watch.
"""

from __future__ import annotations

from datetime import datetime

import httpx

from signal_engine.analysis.breakingtrade import alerts

_QUOTES_TIMEOUT = 10

# Ask the platform to answer from its live feed when the symbol's last tick is at most this
# many seconds old, and from the broker otherwise. The feed already carries every open
# position, so this saves the broker data window the quote would have spent. The caller reads
# the last price either way.
FEED_MAX_AGE_SECONDS = 2


def fetch_ltp(symbol: str, exchange: str = "NSE") -> float | None:
    """Best-effort last traded price via OpenAlgo. None on any failure - a summary missing one
    price is still worth sending; failing the whole report over one bad fetch is not.

    Asks for a feed price no older than FEED_MAX_AGE_SECONDS. A platform that predates the
    option rejects it with HTTP 400; the request is then repeated without it, so the order in
    which the two sides are restarted cannot leave this blind."""
    from signal_engine.common.config import settings

    url = f"{settings.openalgo_base_url}/api/v1/quotes"
    payload = {"apikey": settings.openalgo_api_key, "symbol": symbol, "exchange": exchange}
    try:
        response = httpx.post(
            url, json={**payload, "max_age_seconds": FEED_MAX_AGE_SECONDS}, timeout=_QUOTES_TIMEOUT
        )
        if response.status_code == 400:
            response = httpx.post(url, json=payload, timeout=_QUOTES_TIMEOUT)
        response.raise_for_status()
        ltp = response.json().get("data", {}).get("ltp")
        return float(ltp) if ltp else None
    except Exception:  # noqa: BLE001 - a summary must never crash the poller
        return None


def _side_for(scan_name: str) -> str:
    """Same heuristic alert_transitions() uses to color a scan - kept here rather than shared
    so this module has no import-time dependency on __main__.py."""
    return (
        "short"
        if scan_name.rstrip().endswith(("Down", "Dn", "Trap", "Breakdown", "PDL"))
        else "long"
    )


def _first_seen_watchlist_calls(day: str) -> list[dict]:
    """One row per symbol: its FIRST watchlist alert today, with the scan that fired it and the
    price at that moment (read from the matching snapshot, joined on symbol + HH:MM - alerts
    and snapshots are stamped by different clocks a few seconds apart, so matching to the
    minute is the reliable join, not an exact timestamp).

    Uses alerts._connect() rather than a bare sqlite3.connect() - that one also runs the
    outbox table's schema/migration, which a fresh database won't have yet.
    """
    with alerts._connect() as conn:
        alert_rows = conn.execute(
            "SELECT symbol, scan, MIN(created_at) FROM outbox "
            "WHERE kind = 'intraday_transition' AND date(created_at) = ? "
            "GROUP BY symbol ORDER BY MIN(created_at)",
            (day,),
        ).fetchall()

        calls = []
        for symbol, scan, first_seen in alert_rows:
            minute = first_seen[:16]  # "YYYY-MM-DD HH:MM"
            price_row = conn.execute(
                "SELECT price FROM poll_data WHERE kind = 'market_profile' AND symbol = ? "
                "AND substr(captured_at, 1, 16) = ?",
                (symbol, minute),
            ).fetchone()
            if not price_row or not price_row[0]:
                continue
            calls.append(
                {
                    "symbol": symbol,
                    "scan": scan,
                    "side": _side_for(scan),
                    "entry": float(price_row[0]),
                    "first_seen": first_seen,
                }
            )
    return calls


def _already_sent_today(day: str, scan: str) -> bool:
    """One eod_summary per report per day - the late-day block can run on more than one poll
    (14:50 and 15:05), and a second identical summary is noise, not new information."""
    with alerts._connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM outbox WHERE kind = 'eod_summary' AND scan = ? "
            "AND date(created_at) = ? LIMIT 1",
            (scan, day),
        ).fetchone()
    return row is not None


def _row(c: dict, width: int) -> str:
    if c["pct"] is None:
        return f"  {c['symbol']:<{width}} price unavailable ({c['scan']})"
    return (
        f"  {c['symbol']:<{width}} {c['entry']:>9,.2f} -> {c['ltp']:>9,.2f}  "
        f"{c['pct']:+.2f}%  {c['side']}"
    )


def alert_intraday_eod_summary(day: str, captured_at: datetime) -> bool:
    """Score every symbol first flagged today against its closing price. Records once per day.

    Grouped by outcome (right/wrong/no price) rather than one interleaved list sorted by
    return, since "how many of today's calls actually worked" is the question this answers and
    a reader shouldn't have to tally right/wrong marks down a mixed list to see it. Recorded in
    the outbox table only; it is not posted (see alerts._SIGNAL_KINDS).
    """
    if _already_sent_today(day, "INTRADAY"):
        return False
    calls = _first_seen_watchlist_calls(day)
    if not calls:
        return False

    scored = []
    for call in calls:
        ltp = fetch_ltp(call["symbol"])
        if ltp is None:
            scored.append({**call, "ltp": None, "pct": None, "worked": None})
            continue
        pct = (ltp - call["entry"]) / call["entry"] * 100
        worked = (pct > 0) == (call["side"] == "long")
        scored.append({**call, "ltp": ltp, "pct": pct, "worked": worked})

    right = sorted((c for c in scored if c["worked"] is True), key=lambda c: -c["pct"])
    wrong = sorted((c for c in scored if c["worked"] is False), key=lambda c: c["pct"])
    unresolved = [c for c in scored if c["worked"] is None]
    width = max((len(c["symbol"]) for c in scored), default=8)

    date_label = datetime.strptime(day, "%Y-%m-%d").strftime("%d-%b-%Y")
    # "SCORECARD", not "EOD SUMMARY" - this measures direction-only right/wrong on calls that
    # were mostly never real trades, a different thing from the engine's day results (real
    # P&L on real fills). Both used to share the generic "EOD SUMMARY" title, which let a
    # trader conflate a watchlist hit-rate with an actual trading result.
    lines = [f"BT WATCHLIST SCORECARD {date_label}"]
    if right or wrong:
        lines.append(f"{len(scored)} called | {len(right)} right, {len(wrong)} wrong")
    else:
        lines.append(f"{len(scored)} called | no closing prices available")

    if right:
        lines += ["", f"RIGHT ({len(right)})"] + [_row(c, width) for c in right]
    if wrong:
        lines += ["", f"WRONG ({len(wrong)})"] + [_row(c, width) for c in wrong]
    if unresolved:
        lines += ["", f"NO PRICE ({len(unresolved)})"] + [_row(c, width) for c in unresolved]

    lines += ["", "Informational only - most of these were never real trades."]
    message = "\n".join(lines)

    # Recorded only, not posted into the strategy channel (see alerts._SIGNAL_KINDS).
    alerts.record(
        "eod_summary",
        message,
        scan="INTRADAY",
        deliver=False,
    )
    return True

