"""
Per-strategy performance for the UI-only Strategy P&L page.

`database/strategy_book_db.py` already tracks per-strategy legs (open
quantity, average price, realized P&L) fed from the event bus for both live
and sandbox orders, but it is otherwise read only by Flow's internal
StrategyPnlNode. This module adapts the same read path
(`services/strategy_pnl_service.pnl_from_book`) for a general, session-authed
page instead of Flow's SDK-style client.

Never reports a P&L of zero on a read failure - an unreadable strategy book
or a broker position-book error is returned as an explicit error, since a
silent zero is indistinguishable from a flat, healthy strategy.
"""

from typing import Any

from database.auth_db import get_api_key_for_tradingview
from database.settings_db import get_analyze_mode
from database.strategy_book_db import StrategyBookUnavailable, get_strategy_legs
from services import fill_accounting
from services.holdings_service import get_holdings
from services.positionbook_service import get_positionbook
from services.strategy_daily_performance_service import (
    get_last_session,
    get_session_charge_bases,
)
from services.strategy_pnl_service import pnl_from_book
from utils.logging import get_logger
from utils.session import get_trading_session_date

logger = get_logger(__name__)


def _in_current_session(leg: dict[str, Any], session_date: str) -> bool:
    """Whether a leg belongs on the page, which shows today's session only.

    A leg qualifies only when it was last filled in the current session. Legs from
    earlier sessions (including open CNC/NRML positions) and legs with no recorded
    date are not shown; the Performance page holds history.
    """
    return leg.get("trade_date") == session_date


def get_strategy_performance(
    login_username: str, auth_token: str, broker: str
) -> tuple[bool, dict[str, Any], int]:
    """Realized / unrealized / total P&L for every tracked strategy.

    Mirrors the live/analyze branching `blueprints/orders.py`'s positions
    route uses, since positions differ by mode but the strategy book does not
    (both live and sandbox order.placed events feed the same book).
    """
    current_mode = "analyze" if get_analyze_mode() else "live"

    try:
        # No user_id filter: orders placed via /api/v1/placeorder (e.g. by an
        # external script) carry no user_id in their request body, so the
        # book's StrategyOrderTag.user_id is empty for them. Since a
        # deployment is single-user (see CLAUDE.md), reading every leg is
        # correct rather than a leak.
        #
        # Filtered to the current mode: a paper and a live position of the
        # same (strategy, symbol, exchange, product) are separate rows (see
        # upgrade/migrate_strategy_book_mode.py) - mixing them back together
        # here would reintroduce the exact ambiguity that migration removed.
        # Pre-migration rows (mode='unknown') are deliberately excluded, not
        # just kept separate - they predate several known accounting bugs in
        # this data (see the sandbox P&L undercount and EOD partial-exit
        # fixes), so they are untrusted rather than merely unattributed.
        if fill_accounting.page_source_enabled(current_mode):
            legs = fill_accounting.page_legs(get_trading_session_date())
        else:
            legs = get_strategy_legs(mode=current_mode)
    except StrategyBookUnavailable as exc:
        logger.error(f"Strategy P&L unavailable: {exc}")
        return False, {"status": "error", "message": f"Strategy book unavailable: {exc}"}, 503

    if get_analyze_mode():
        api_key = get_api_key_for_tradingview(login_username)
        if not api_key:
            return (
                False,
                {"status": "error", "message": "API key required for analyze mode"},
                400,
            )
        success, response, status_code = get_positionbook(api_key=api_key)
    else:
        success, response, status_code = get_positionbook(auth_token=auth_token, broker=broker)

    if not success:
        message = response.get("message", "Position book unavailable")
        logger.error(f"Strategy P&L: could not fetch positions: {message}")
        return (
            False,
            {
                "status": "error",
                "message": f"Position book unavailable, cannot value open legs: {message}",
            },
            status_code if status_code >= 400 else 502,
        )

    positions = response.get("data") or []
    if not isinstance(positions, list):
        positions = []

    # T+1 settlement moves a CNC leg out of the position book entirely into
    # holdings (sandbox/holdings_manager.py's process_t1_settlement) - the
    # leg is still genuinely open (same quantity/cost basis in the strategy
    # book), just tracked in a different table, so without this it would
    # read as "unpriced" with zero unrealized P&L for its whole holding
    # period even though it never closed. Appended as price-only entries -
    # pnl_from_book only reads symbol/exchange/product/ltp from this list.
    if get_analyze_mode():
        holdings_success, holdings_response, _ = get_holdings(api_key=api_key)
    else:
        holdings_success, holdings_response, _ = get_holdings(auth_token=auth_token, broker=broker)
    if holdings_success:
        holdings = ((holdings_response.get("data") or {}).get("holdings")) or []
        if isinstance(holdings, list):
            positions.extend(
                {
                    "symbol": h.get("symbol"),
                    "exchange": h.get("exchange"),
                    "product": h.get("product") or "CNC",
                    "ltp": h.get("ltp"),
                }
                for h in holdings
                if isinstance(h, dict)
            )

    session_date = get_trading_session_date()
    legs = [leg for leg in legs if _in_current_session(leg, session_date)]
    grouped = pnl_from_book(legs, positions)
    strategies = list(grouped.values())

    body = {
        "status": "success",
        "mode": current_mode,
        "strategies": strategies,
        "count": len(strategies),
        "last_session": get_last_session(current_mode),
    }
    if fill_accounting.page_source_enabled(current_mode):
        body["data_quality"] = fill_accounting.data_quality(session_date, session_date)
        bases = get_session_charge_bases(current_mode, session_date)
        if bases is not None:
            body["charge_bases"] = bases["total"]
            for strategy in strategies:
                strategy["charge_bases"] = bases["strategies"].get(strategy["strategy"])
    return True, body, 200
