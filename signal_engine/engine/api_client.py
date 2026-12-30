"""Async wrapper for OpenAlgo REST API calls.

All endpoints respect OpenAlgo's analyze mode automatically:
- Live mode: returns real broker data
- Analyze mode: returns sandbox data (1Cr virtual capital)

Every call goes through one of two transports:
- `_post_json`  — raises on HTTP >= 400; for endpoints where a failed request means
                  "no answer" and the caller falls back to a safe default.
- `_post_tolerant` — never raises on HTTP status; for endpoints where the error body
                  carries the reason the caller needs to report.
"""

import asyncio
import re
import time
from datetime import datetime

import httpx
from loguru import logger

from signal_engine.common.config import settings
from signal_engine.engine.order_reconcile import BookMatch, classify_book_detail
from signal_engine.common.timeutils import IST


class MarginAPIError(Exception):
    """Raised when the Margin API fails after all retries."""


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------

def _url(path: str) -> str:
    """Absolute URL for an OpenAlgo v1 endpoint."""
    return f"{settings.openalgo_base_url}/api/v1/{path}"


def _auth(**extra) -> dict:
    """Request body carrying the API key, plus any endpoint-specific fields."""
    return {"apikey": settings.openalgo_api_key, **extra}


def _json_or_empty(response) -> dict:
    """Parse a JSON body, tolerating endpoints that answer with a non-JSON error page."""
    if response.headers.get("content-type", "").startswith("application/json"):
        return response.json()
    return {}


#: One shared client for the process, so connections are kept alive between calls. Every
#: request used to build and tear down its own AsyncClient: at tracking.poll_interval of 5s
#: that is roughly 700 TCP handshakes an hour against OpenAlgo for the position poll alone,
#: each one a socket opened and closed. Created lazily on first use because there is no
#: event loop at import time.
_client: "httpx.AsyncClient | None" = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=settings.api_timeout)
    return _client


async def close_client() -> None:
    """Close the shared client. Called on engine shutdown; idempotent."""
    global _client
    if _client is not None and not _client.is_closed:
        try:
            await _client.aclose()
        except Exception:  # noqa: BLE001 - a close failure must not break shutdown
            pass
    _client = None


async def _post_json(path: str, payload: dict) -> dict:
    """POST and return the parsed body. Raises on connection failure or HTTP >= 400."""
    response = await _get_client().post(_url(path), json=payload)
    response.raise_for_status()
    return response.json()


async def _post_tolerant(path: str, payload: dict):
    """POST without raising on HTTP status.

    Returns the raw response so callers can reach `status_code` and, when the body is
    not JSON, `text` for the failure reason.
    """
    return await _get_client().post(_url(path), json=payload)


# ---------------------------------------------------------------------------
# Account state
# ---------------------------------------------------------------------------

#: (monotonic time, answer) of the last successful fetch_trading_mode, for callers that accept a
#: slightly old answer (max_age_seconds > 0). A failed read is never stored.
_mode_cache: "tuple[float, tuple[str, bool]] | None" = None


def entry_mode_max_age() -> float:
    """Seconds an entry may reuse OpenAlgo's analyze/live answer (breakingtrade_latency)."""
    from signal_engine.common import latency_config

    return latency_config.get().trading_mode_cache_seconds


async def fetch_trading_mode(max_age_seconds: float = 0.0) -> tuple[str, bool]:
    """Check if OpenAlgo is in live or analyze mode.

    Returns (mode_str, is_analyze) e.g. ("analyze", True) or ("live", False).
    Returns ("unknown", False) on failure.

    max_age_seconds > 0 reuses the last successful answer no older than that. Every entry asked
    twice (capital, then sizing), so a burst of N entries sent 2N requests to a server that
    answers one at a time. The default 0 always asks, which is what the mode-flip check needs.
    """
    global _mode_cache
    if max_age_seconds > 0 and _mode_cache is not None:
        if time.monotonic() - _mode_cache[0] <= max_age_seconds:
            return _mode_cache[1]
    try:
        data = await _post_json("analyzer", _auth())
        if data.get("status") != "success":
            return ("unknown", False)
        mode_data = data.get("data", {})
        is_analyze = bool(mode_data.get("analyze_mode", False))
        mode_str = mode_data.get("mode", "unknown")
        answer = (mode_str, is_analyze)
        if mode_str != "unknown":
            _mode_cache = (time.monotonic(), answer)
        return answer
    except Exception as e:
        logger.error(f"Failed to fetch trading mode: {type(e).__name__}: {e}")
        return ("unknown", False)


async def fetch_available_capital() -> float:
    """Fetch available capital for position sizing.

    Priority:
    1. If sandbox_capital is set in config and mode is analyze -> use override
    2. Otherwise fetch from OpenAlgo /api/v1/funds (live or sandbox)

    Retries up to 3 times with 2s backoff to ride out transient session expiry errors
    (the OpenAlgo server auto-refreshes the broker session on the first failed call).

    Returns 0.0 only after all retries are exhausted.
    """
    # Check for sandbox capital override
    if settings.sandbox_capital > 0:
        _, is_analyze = await fetch_trading_mode(entry_mode_max_age())
        if is_analyze:
            logger.info(f"Using sandbox capital override: {settings.sandbox_capital:,.2f} INR")
            return settings.sandbox_capital

    max_retries = 3
    retry_delay = 2.0

    for attempt in range(1, max_retries + 1):
        try:
            data = await _post_json("funds", _auth())
            if data.get("status") != "success":
                logger.warning(f"Funds API non-success (attempt {attempt}/{max_retries}): {data}")
            else:
                available = float(data.get("data", {}).get("availablecash", 0))
                if available > 0:
                    logger.debug(f"Available capital: {available:,.2f} INR")
                    return available
                logger.warning(
                    f"Funds API returned 0 capital (attempt {attempt}/{max_retries}) — "
                    "broker session may be refreshing"
                )
        except Exception as e:
            logger.warning(f"Funds API error (attempt {attempt}/{max_retries}): {e}")

        if attempt < max_retries:
            await asyncio.sleep(retry_delay)

    logger.error(f"Failed to fetch capital after {max_retries} attempts")
    return 0.0


async def fetch_funds_available() -> float | None:
    """The broker/sandbox's REAL available cash. Returns None when it cannot be read.

    Deliberately separate from fetch_available_capital(), which substitutes
    sizing.sandbox_capital in analyze mode and so can never answer "what is actually left".
    That gap cost 14 of 2026-09-11's 26 validated signals: the engine sized every one off the
    Rs 1,00,000 override while the sandbox held Rs 3,073, and each order bounced at the
    broker as "Insufficient funds" - recorded as a broker REJECTION rather than as the
    capacity limit it was.

    None, not 0.0, on failure: "unknown" must never be read as "broke", or a transient funds
    API blip would block every entry.
    """
    try:
        data = await _post_json("funds", _auth())
    except Exception as e:
        logger.warning(f"Funds API unreadable: {e}")
        return None
    if data.get("status") != "success":
        logger.warning(f"Funds API non-success: {data}")
        return None
    try:
        return float(data.get("data", {}).get("availablecash", 0))
    except (TypeError, ValueError):
        return None


async def fetch_realised_pnl() -> float | None:
    """Fetch day's realised P&L from funds endpoint.

    Returns m2mrealized value, or None when it cannot be read. A failed read is unknown, not
    zero: booking 0.0 resets the realised baseline, and the next good read then books the whole
    day's realised P&L as a single close.
    """
    try:
        data = await _post_json("funds", _auth())
        if data.get("status") != "success":
            logger.error(f"Failed to fetch realised PnL: funds returned {data.get('status')!r}")
            return None
        return float(data.get("data", {}).get("m2mrealized", 0))
    except Exception as e:
        logger.error(f"Failed to fetch realised PnL: {e}")
        return None


# ---------------------------------------------------------------------------
# Positions
# ---------------------------------------------------------------------------

async def fetch_net_position(symbol: str, strategy: str, exchange: str, product: str):
    """Signed NET broker quantity for a symbol, or None when the API call failed.

    OpenAlgo's openposition nets by symbol and product across every strategy tag, so this is
    the combined position, not one strategy's. Use PositionTracker.fetch_own_position to get
    the caller's share. A failure is None, never -1, so a one-share short (-1) is not
    mistaken for an error (the removed fetch_open_position used -1 for both).
    """
    if not product:
        # Unknown product: openposition would answer 0 for a row under another product, which is
        # not proof of a flat position. Unknown stays unknown.
        logger.warning(f"Position read for {symbol} skipped: product unknown")
        return None
    payload = _auth(strategy=strategy, symbol=symbol, exchange=exchange, product=product)
    try:
        data = await _post_json("openposition", payload)
        if data.get("status") != "success":
            return None
        return int(data.get("quantity", 0))
    except Exception as e:
        logger.error(f"Failed to fetch position for {symbol}: {type(e).__name__}: {e}")
        return None


async def fetch_positionbook():
    """Fetch all open positions in a single API call.

    Returns list of position dicts on success (a real empty list is []), None on failure or when
    the success answer carries no list (unknown, never an empty book).
    Each dict has: symbol, exchange, product, quantity, pnl, average_price, ltp.
    Retries up to 3 times with 2s backoff to ride out transient broker disconnects.
    """
    max_retries = 3
    retry_delay = 2.0

    for attempt in range(1, max_retries + 1):
        try:
            data = await _post_json("positionbook", _auth())
            if data.get("status") != "success":
                logger.warning(f"Positionbook API returned non-success: {data}")
                return None
            book = data.get("data")
            if not isinstance(book, list):
                # A success answer with no usable book is UNKNOWN, never an empty (flat) book.
                logger.warning(f"Positionbook API returned no position list: {data}")
                return None
            return book
        except Exception as e:
            logger.warning(f"Positionbook fetch attempt {attempt}/{max_retries}: {e}")
            if attempt < max_retries:
                await asyncio.sleep(retry_delay)

    logger.error(f"Failed to fetch positionbook after {max_retries} attempts")
    return None


async def fetch_orderbook():
    """Fetch the day's orders in a single call. Returns a list on success, None on failure.

    Used by startup reconciliation to recover the live SL order id for each restored
    position — see startup._match_open_sl_orders(). Same retry shape as fetch_positionbook.
    """
    max_retries = 3
    retry_delay = 2.0

    for attempt in range(1, max_retries + 1):
        try:
            data = await _post_json("orderbook", _auth())
            if data.get("status") != "success":
                logger.warning(f"Orderbook API returned non-success: {data}")
                return None
            payload = data.get("data", [])
            # OpenAlgo returns either a bare list or {"orders": [...]} depending on broker.
            if isinstance(payload, dict):
                return payload.get("orders", [])
            return payload
        except Exception as e:
            logger.warning(f"Orderbook fetch attempt {attempt}/{max_retries}: {e}")
            if attempt < max_retries:
                await asyncio.sleep(retry_delay)

    logger.error(f"Failed to fetch orderbook after {max_retries} attempts")
    return None


def match_recent_complete_order(
    book: list, symbol: str, action: str, quantity: int, since: datetime,
    exclude: frozenset = frozenset(), strategy: str = "",
) -> BookMatch:
    """This symbol's same-side, same-size orders, split by how sure the match to a send is.

    Only `complete` (a readable stamp at or after `since`) identifies the order. `ambiguous`
    holds copies whose stamp is unreadable or a few seconds before `since`: they can neither be
    adopted nor ruled out, so a caller holds the order as unconfirmed rather than adopting or
    resending (owner rule 2026-10-26). Ids in `exclude` (already booked) are skipped, and with
    `strategy` an order tagged for another strategy is not a copy.
    """
    return classify_book_detail(book, symbol, action, quantity, since, strategy, exclude)


def find_recent_complete_order_id(
    book: list, symbol: str, action: str, quantity: int, since: datetime,
    exclude: frozenset = frozenset(),
) -> str:
    """Id of the first COMPLETE order on `symbol` with this action and quantity that is a
    DEFINITE match (readable stamp at or after `since`), or "" when there is none.

    A filled MARKET order shows "complete" immediately, so recency is the only way to avoid
    adopting an unrelated earlier fill of the same symbol, action and size. `since` should
    carry no sub-second part: broker timestamps are whole seconds, so a fill stamped in the
    same second as the send would otherwise read as older and be skipped. An unreadable stamp
    never identifies the order; use match_recent_complete_order to see such copies.
    """
    match = match_recent_complete_order(book, symbol, action, quantity, since, exclude)
    return match.complete[0] if match.complete else ""


async def close_all_positions(strategy: str) -> bool:
    """Close all open positions for a strategy via OpenAlgo API.

    Returns True on success, False on failure.
    """
    try:
        response = await _post_tolerant("closeposition", _auth(strategy=strategy))
        if response.status_code >= 400:
            logger.warning(f"Close positions returned HTTP {response.status_code}")
            return False
        data = _json_or_empty(response)
        if data.get("status") == "error":
            logger.warning(f"Close positions failed: {data.get('message', 'unknown')}")
            return False
        return True
    except Exception as e:
        logger.error(f"Failed to close all positions: {e}")
        return False


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------

_BODY_PRE_CAP = 20000
_VALUE = r"(?:\"[^\"]*\"|'[^']*'|"
_MASK_WHOLE = re.compile(
    r"(?i)((?:authorization|set-cookie|cookie)[\"']?\s*[:=]\s*)"
    + _VALUE + r"[^\r\n&}\"']*)"
)
_MASK_KEYED = re.compile(
    r"(?i)(?<![A-Za-z0-9])([\w-]*(?:api[_-]?key|token|secret|passw(?:or)?d|session|totp)[\w-]*|sid)"
    r"([\"']?\s*[:=]\s*)" + _VALUE + r"[^\s,&;}\"']+)"
)
# Prose form ("Invalid apikey AB12CD34", "bad token tkn_X"): keyword, space, then a value that
# looks like a credential (>= 6 chars with a digit or one of _ . - ~ + / =), so plain words stay.
_MASK_PROSE = re.compile(
    r"(?i)\b((?:api[_-]?key|token|secret|passw(?:or)?d|session(?:[_-]?id)?|totp)\s+)"
    r"(?=[A-Za-z0-9._~+/=-]{6,})([A-Za-z0-9]*[0-9_.~+/=-][A-Za-z0-9._~+/=-]*)"
)
_MASK_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")


def _masked_body(response, limit: int = 300) -> str:
    """Response body for a failure log line: key/token values masked, capped at `limit`."""
    try:
        text = str(response.text or "")[:_BODY_PRE_CAP]
        key = getattr(settings, "openalgo_api_key", "") or ""
        if key:
            text = text.replace(key, "***")
        # Whole-credential headers (scheme word + token, cookie lists): mask to the closing
        # quote, or to end of line / & / } when unquoted.
        text = _MASK_WHOLE.sub(r"\1***", text)
        text = _MASK_KEYED.sub(r"\1\2***", text)
        text = _MASK_BEARER.sub("Bearer ***", text)
        text = _MASK_PROSE.sub(r"\1***", text)
        text = " ".join(text.split())
        return text[:limit] + ("..." if len(text) > limit else "")
    except Exception:
        return "<unreadable body>"


async def cancel_order(order_id: str, strategy: str) -> bool:
    """Cancel a pending order by order ID.

    Returns True on success, False on any failure.
    """
    payload = _auth(strategy=strategy, orderid=order_id)
    try:
        response = await _post_tolerant("cancelorder", payload)
        if response.status_code >= 400:
            logger.warning(f"Cancel order {order_id} returned HTTP {response.status_code}")
            # Body on its own INFO line: signature() keys on the WARNING's first line, and a
            # varying body there would split one error kind into many signatures.
            logger.info(
                f"Cancel order {order_id} HTTP {response.status_code} body: {_masked_body(response)}"
            )
            return False
        data = _json_or_empty(response)
        if data.get("status") != "success":
            logger.warning(f"Cancel order {order_id} returned non-success: {data.get('message', 'unknown')}")
            return False
        return True
    except Exception as e:
        logger.error(f"Failed to cancel order {order_id}: {e}")
        return False


async def cancel_all_orders(strategy: str) -> bool:
    """Cancel all pending orders for a strategy via OpenAlgo API.

    Returns True on success, False on failure.
    """
    try:
        response = await _post_tolerant("cancelallorder", _auth(strategy=strategy))
        if response.status_code >= 400:
            logger.warning(f"Cancel all orders returned HTTP {response.status_code}")
            return False
        data = _json_or_empty(response)
        if data.get("status") == "error":
            logger.warning(f"Cancel all orders failed: {data.get('message', 'unknown')}")
            return False
        return True
    except Exception as e:
        logger.error(f"Failed to cancel all orders: {e}")
        return False


async def fetch_order_status(order_id: str, strategy: str) -> str:
    """Fetch current status of an order.

    Returns the orderstatus string (e.g. "complete", "pending") or "" on error.
    """
    payload = _auth(strategy=strategy, orderid=order_id)
    try:
        data = await _post_json("orderstatus", payload)
        if data.get("status") != "success":
            logger.warning(f"Order status {order_id} returned non-success: {data}")
            return ""
        d = data.get("data", {})
        return str(d.get("order_status") or d.get("orderstatus", ""))
    except Exception as e:
        logger.error(f"Failed to fetch order status for {order_id}: {e}")
        return ""


async def fetch_order_detail(order_id: str, strategy: str) -> dict | None:
    """ONE orderstatus read: the reply's data dict, or None on any failure / non-success reply.

    Used by the EOD stop gate, which needs the status and the filled quantity from the same
    answer. Read only; no retry.
    """
    try:
        data = await _post_json("orderstatus", _auth(strategy=strategy, orderid=order_id))
        if data.get("status") != "success":
            return None
        detail = data.get("data")
        return detail if isinstance(detail, dict) else None
    except Exception as e:
        logger.error(f"Failed to fetch order detail for {order_id}: {e}")
        return None


async def fetch_order_fill_price(order_id: str, strategy: str, max_attempts: int = 3) -> float | None:
    """Fetch average fill price for a completed order.

    Polls up to max_attempts times with 1s delay — MARKET orders fill in < 1s but
    the broker may take a moment to update order status.

    Returns avg fill price (float) when orderstatus == "complete".
    Returns None if order is not yet filled, was rejected, or on API error.
    """
    payload = _auth(strategy=strategy, orderid=order_id)
    last_error = None

    for attempt in range(1, max_attempts + 1):
        try:
            data = await _post_json("orderstatus", payload)
            if data.get("status") != "success":
                return None
            order_data = data.get("data", {})
            status = str(order_data.get("order_status") or order_data.get("orderstatus", "")).lower()
            if status == "complete":
                price = _avg_fill_price(order_data)
                return price
            if status in ("rejected", "cancelled"):
                return None
            # pending/open — wait and retry
        except Exception as e:
            last_error = e
            logger.debug(f"Fill price fetch attempt {attempt}/{max_attempts} for {order_id}: {e}")

        if attempt < max_attempts:
            await asyncio.sleep(1)

    # Every attempt failed or the order never reached "complete". Say so ONCE, at WARNING.
    #
    # This used to return None with nothing above DEBUG, which hid a dependency that had
    # stopped working: on 2026-09-11 `/api/v1/orderstatus` answered 404 ("Order not found in
    # orderbook") to 564 of 568 calls and errors_*.jsonl recorded none of it. The engine then
    # falls back to the SIGNAL's entry price, which silently disables
    # no_progress.use_fill_price_for_progress and makes every R-multiple and day-summary
    # entry a quote rather than a fill - the fetch_bars UTC failure mode, again.
    if max_attempts == 1 and last_error is None:
        # A single-attempt poll of a resting stop that has not triggered yet is the normal
        # case (tracker polls every ~20 s), not a failure: keep it out of the WARNING stream.
        logger.debug(f"Order {order_id} not complete yet (single-attempt poll); no fill price")
        return None
    detail = f": {last_error}" if last_error else " (order never reported complete)"
    logger.warning(
        f"Could not read the fill price for order {order_id} after {max_attempts} attempts"
        f"{detail}. Falling back to the signal's entry price - progress, R-multiples and the "
        "day summary will use the quoted entry, not the actual fill."
    )
    return None


def _avg_fill_price(order_data: dict) -> float | None:
    """Read the average fill price, trying the field names different brokers use."""
    raw = (
        order_data.get("avgprice")
        or order_data.get("average_price")
        or order_data.get("averageprice")
        or order_data.get("price")
    )
    return float(raw) if raw else None


# ---------------------------------------------------------------------------
# Margin
# ---------------------------------------------------------------------------

async def fetch_margin(
    symbol: str,
    exchange: str,
    action: str,
    quantity: int,
    product: str,
    pricetype: str = "MARKET",
    price: float = 0.0,
) -> float:
    """Fetch actual broker margin for a proposed order via OpenAlgo Margin API.

    Returns total_margin_required in INR.
    Retries on network/timeout failures. Raises MarginAPIError on all failures — no fallback.
    """
    payload = _auth(positions=[{
        "exchange": exchange,
        "symbol": symbol,
        "action": action,
        "quantity": str(quantity),
        "product": product,
        "pricetype": pricetype,
        "price": str(price),
        "trigger_price": "0",
    }])

    for attempt in range(1, settings.margin_api_retries + 1):
        try:
            response = await _post_tolerant("margin", payload)
            data = _json_or_empty(response)

            if response.status_code >= 400:
                reason = data.get("message", response.text)
                raise MarginAPIError(f"HTTP {response.status_code}: {reason}")

            if data.get("status") != "success":
                raise MarginAPIError(f"Margin API: {data.get('message', 'unknown error')}")

            margin = float(data["data"]["total_margin_required"])
            logger.debug(f"Margin for {symbol} qty={quantity}: {margin:,.2f}")
            return margin

        except MarginAPIError:
            raise  # Application-level errors: no retry (bad symbol, wrong exchange, etc.)
        except Exception as e:
            logger.warning(f"Margin API attempt {attempt}/{settings.margin_api_retries} for {symbol}: {e}")
            if attempt < settings.margin_api_retries:
                await asyncio.sleep(settings.bracket_retry_delay)

    raise MarginAPIError(f"Margin API failed after {settings.margin_api_retries} attempts for {symbol}")
