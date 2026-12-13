import json

from database.token_db import get_oa_symbol, get_symbol
from utils.logging import get_logger

logger = get_logger(__name__)


def _log_unavailable_book(response, book):
    """Log a Flattrade book read that returned no rows, at the level it deserves.

    PiConnect answers an empty order, trade or position book with
    {"stat": "Not_Ok", "emsg": "no data"}. That is the normal answer on a flat
    account, and the order-update poller reads the order book every
    ORDER_POLL_INTERVAL seconds (5 by default), so it is logged at debug. Any
    other Not_Ok, such as "Session Expired :  Invalid Session Key", is a failed
    read and is logged as a warning carrying the broker's message.

    Args:
        response: The raw PiConnect response, a dict or None.
        book: The book's name for the log line, e.g. "order book".
    """
    if response is None:
        logger.warning(f"Flattrade returned no response for the {book}.")
        return
    emsg = str(response.get("emsg", "")).strip()
    if "no data" in emsg.lower():
        logger.debug(f"Flattrade {book} is empty ({emsg}).")
        return
    logger.warning(f"Flattrade could not read the {book}: {emsg or response}")


# Flattrade (Noren) order statuses arrive with underscores ("TRIGGER_PENDING")
# and inconsistent casing ("Open" / "OPEN", "REJECT" / "REJECTED"), so normalize
# the separator and case before matching.
_COMPLETE_STATUSES = {"COMPLETE"}
_REJECTED_STATUSES = {"REJECTED", "REJECT"}
_CANCELLED_STATUSES = {"CANCELED", "CANCELLED"}
# Still working at the exchange, i.e. modifiable/cancellable. A stop-loss order
# waiting for its trigger sits in TRIGGER_PENDING and must surface as "open" so
# the order book offers Modify/Cancel.
_OPEN_STATUSES = {
    "OPEN",
    "PENDING",
    "TRIGGER PENDING",
    "NEW",
    "REPLACED",
    "OPEN PENDING",
    "MODIFY PENDING",
    "CANCEL PENDING",
    "AFTER MARKET ORDER REQ RECEIVED",
}


def normalize_order_status(raw_status):
    """Map a Flattrade status to an OpenAlgo status (open/complete/cancelled/rejected)."""
    status = str(raw_status or "").strip().upper().replace("_", " ")
    if status in _COMPLETE_STATUSES:
        return "complete"
    if status in _OPEN_STATUSES:
        return "open"
    if status in _REJECTED_STATUSES:
        return "rejected"
    if status in _CANCELLED_STATUSES:
        return "cancelled"
    return status.lower()


def _normalise_product(order):
    """Convert the Noren product code of one book row to the OpenAlgo name, in place.

    C -> CNC on NSE/BSE, I -> MIS on any exchange, M -> NRML on NFO/MCX/BFO/CDS.
    Any other code (including M on NSE/BSE, C on a derivative exchange, unknown
    or empty codes) is left exactly as received. Used by the order, trade and
    position book mappers so all three agree; independent of the symbol lookup.
    """
    if (order["exch"] == "NSE" or order["exch"] == "BSE") and order["prd"] == "C":
        order["prd"] = "CNC"

    elif order["prd"] == "I":
        order["prd"] = "MIS"

    elif order["exch"] in ["NFO", "MCX", "BFO", "CDS"] and order["prd"] == "M":
        order["prd"] = "NRML"


def map_order_data(order_data):
    """
    Processes and modifies a list of order dictionaries based on specific conditions.

    Parameters:
    - order_data: A list of dictionaries, where each dictionary represents an order.

    Returns:
    - The modified order_data with updated 'tradingsymbol' and 'product' fields.
    """
    # Check if 'data' is None
    if order_data is None or (isinstance(order_data, dict) and order_data.get("stat") == "Not_Ok"):
        _log_unavailable_book(order_data, "order book")
        order_data = {}  # or set it to an empty list if it's supposed to be a list
    else:
        order_data = order_data

    if order_data:
        for order in order_data:
            # Extract the instrument_token and exchange for the current order
            symboltoken = order["token"]
            exchange = order["exch"]

            # Use the get_symbol function to fetch the symbol from the database
            symbol_from_db = get_symbol(symboltoken, exchange)

            # Check if a symbol was found; if so, update the trading_symbol in the current order
            if symbol_from_db:
                order["tsym"] = symbol_from_db
            else:
                logger.warning(
                    f"Symbol not found for token {symboltoken} and exchange {exchange}. Keeping original trading symbol."
                )

            # Product, price type and the price fallback are independent of the
            # symbol lookup, so map them unconditionally - otherwise a lookup
            # miss leaves raw Noren values (e.g. "SL-LMT") that the order book's
            # Modify dialog cannot match.
            _normalise_product(order)

            price_type = str(order.get("prctyp") or "").upper()
            if price_type == "MKT":
                order["prctyp"] = "MARKET"
            elif price_type == "LMT":
                order["prctyp"] = "LIMIT"
            elif price_type in ("SL-MKT", "SLMKT"):
                order["prctyp"] = "SL-M"
            elif price_type in ("SL-LMT", "SLLMT"):
                order["prctyp"] = "SL"

            # NEW: Use avgprc if instname and avgprc are present (highest priority)
            # Runs after the price-type mapping above, which the fallback reads.
            if order.get("instname") and order.get("avgprc"):
                avgprc = order.get("avgprc", 0)
                if avgprc and float(avgprc) > 0:
                    order["prc"] = avgprc
                    logger.debug(
                        f"Updated price from avgprc for order with instname: {order.get('norenordno', '')} - Price: {avgprc}"
                    )

            # EXISTING: Price logic for MARKET and SL-M orders (fallback)
            elif order.get("prctyp") in ["MARKET", "SL-M"] and float(order.get("prc", 0)) == 0.0:
                rprc = order.get("rprc", 0)
                if rprc and float(rprc) > 0:
                    order["prc"] = rprc
                    logger.debug(
                        f"Updated price from rprc for {order['prctyp']} order: {order.get('norenordno', '')}"
                    )

    return order_data


def calculate_order_statistics(order_data):
    """
    Calculates statistics from order data, including totals for buy orders, sell orders,
    completed orders, open orders, and rejected orders.

    Parameters:
    - order_data: A list of dictionaries, where each dictionary represents an order.

    Returns:
    - A dictionary containing counts of different types of orders.
    """
    # Initialize counters
    total_buy_orders = total_sell_orders = 0
    total_completed_orders = total_open_orders = total_rejected_orders = 0

    if order_data:
        for order in order_data:
            # Count buy and sell orders
            if order["trantype"] == "B":
                order["trantype"] = "BUY"
                total_buy_orders += 1
            elif order["trantype"] == "S":
                order["trantype"] = "SELL"
                total_sell_orders += 1

            # Count orders based on their status
            status = normalize_order_status(order.get("status"))
            if status == "complete":
                total_completed_orders += 1
            elif status == "open":
                total_open_orders += 1
            elif status == "rejected":
                total_rejected_orders += 1

    # Compile and return the statistics
    return {
        "total_buy_orders": total_buy_orders,
        "total_sell_orders": total_sell_orders,
        "total_completed_orders": total_completed_orders,
        "total_open_orders": total_open_orders,
        "total_rejected_orders": total_rejected_orders,
    }


def _int_or_zero(value) -> int:
    """Coerce a Noren numeric field to int. Noren sends them as strings and
    omits them entirely on an order that has never traded."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _int_or_none(value):
    """Coerce a Noren numeric field to a non-negative int, or None when it is missing or malformed.

    For the FILLED quantity only (BUG-084): a missing, empty or malformed value is UNKNOWN,
    never 0. Only a readable value (including an explicit "0") maps to a number.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if number != number or number < 0 or number == float("inf") or number != int(number):
        return None
    return int(number)


def _float_or_zero(value) -> float:
    """Coerce a Noren numeric field to float, defaulting to 0.0."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def transform_order_data(orders):
    # Handle None or empty orders
    if orders is None:
        logger.warning("No order data available - orders is None")
        return []

    if not orders:
        logger.debug("No orders found - empty list")
        return []

    transformed_orders = []

    for order in orders:
        # Make sure each item is indeed a dictionary
        if not isinstance(order, dict):
            logger.warning(
                f"Warning: Expected a dict, but found a {type(order)}. Skipping this item."
            )
            continue

        transformed_order = {
            "symbol": order.get("tsym", ""),
            "exchange": order.get("exch", ""),
            "action": order.get("trantype", ""),
            "quantity": order.get("qty", 0),
            "price": order.get("prc", 0.0),
            "trigger_price": order.get("trgprc", 0.0),
            "pricetype": order.get("prctyp", ""),
            "product": order.get("prd", ""),
            "orderid": order.get("norenordno", ""),
            "order_status": normalize_order_status(order.get("status")),
            "rejection_reason": order.get("rejreason", ""),
            "timestamp": order.get("norentm", ""),
            # Fill state. Flattrade's OrderBook returns "fillshares" (total
            # traded quantity) and "avgprc" (average traded price) - see
            # broker-api-docs/flattrade-api-docs/03-orders.md, Order Book
            # response - but this mapping used to drop both.
            #
            # That is load-bearing for order updates. Flattrade now ingests them
            # by polling the normalized orderbook
            # (websocket_proxy/order_adapter.py::PollingOrderUpdateAdapter),
            # which detects a change by diffing (order_status, filled_quantity)
            # per orderid. With filled_quantity absent it read 0 on every poll,
            # so a partial fill that left the order OPEN changed nothing and
            # published no event - the fill was invisible until the order
            # reached a terminal state. Emitting these three fields is what
            # makes partial fills observable on that path (issue #1806).
            # BUG-084: a missing, empty or malformed "fillshares" is UNKNOWN (None), never 0: the
            # signal engine must not read "cannot tell" as "nothing filled". An explicit "0" stays
            # 0. pending_quantity is None as well when the fill is unknown. Every consumer found
            # (orderbook_service, order_adapter polling, postback, strategy_book_reconciler,
            # strategy_module order events) reads these with `or 0`, so None is safe there.
            "filled_quantity": _int_or_none(order.get("fillshares")),
            "pending_quantity": (
                None
                if _int_or_none(order.get("fillshares")) is None
                else max(_int_or_zero(order.get("qty")) - _int_or_none(order.get("fillshares")), 0)
            ),
            "average_price": _float_or_zero(order.get("avgprc")),
        }

        transformed_orders.append(transformed_order)

    return transformed_orders


def map_trade_data(trade_data):
    """
    Processes and modifies a list of order dictionaries based on specific conditions.

    Parameters:
    - order_data: A list of dictionaries, where each dictionary represents an order.

    Returns:
    - The modified order_data with updated 'tradingsymbol' and 'product' fields.
    """
    # Check if 'data' is None
    if trade_data is None or (isinstance(trade_data, dict) and trade_data.get("stat") == "Not_Ok"):
        _log_unavailable_book(trade_data, "trade book")
        trade_data = {}  # or set it to an empty list if it's supposed to be a list
    else:
        trade_data = trade_data

    if trade_data:
        for order in trade_data:
            # Extract the instrument_token and exchange for the current order
            symbol = order["tsym"]
            exchange = order["exch"]

            # Use the get_symbol function to fetch the symbol from the database
            symbol_from_db = get_oa_symbol(symbol, exchange)

            # Product is independent of the symbol lookup: normalise it either way.
            _normalise_product(order)

            # Check if a symbol was found; if so, update the trading_symbol in the current order
            if symbol_from_db:
                order["tsym"] = symbol_from_db
                if order["trantype"] == "B":
                    order["trantype"] = "BUY"
                elif order["trantype"] == "S":
                    order["trantype"] = "SELL"

            else:
                logger.warning(
                    f"Unable to find the symbol {symbol} and exchange {exchange}. Keeping original trading symbol."
                )

    return trade_data


def transform_tradebook_data(tradebook_data):
    """Map PiConnect TradeBook rows to OpenAlgo's tradebook format.

    PiConnect returns one row per fill, not per order. Each row carries the
    order's quantity in "qty" and the order's running average in "avgprc", and
    that fill's own quantity and price in "flqty" and "flprc". An order filled
    in two parts therefore comes back as two rows that both say qty 120, so
    reading "qty" counted it twice (#2464). Each row is mapped from its fill
    fields; "qty" and "avgprc" are read only when a row has no fill field.
    """
    transformed_data = []
    for trade in tradebook_data:
        fill_qty = trade.get("flqty")
        fill_price = trade.get("flprc")
        quantity = _int_or_zero(trade.get("qty") if fill_qty is None else fill_qty)
        # Format numeric values to 2 decimal places for tradebook only
        avg_price = round(
            _float_or_zero(trade.get("avgprc") if fill_price is None else fill_price), 2
        )
        trade_value = round(avg_price * quantity, 2)

        transformed_trade = {
            "symbol": trade.get("tsym", ""),
            "exchange": trade.get("exch", ""),
            "product": trade.get("prd", ""),
            "action": trade.get("trantype", ""),
            "quantity": quantity,
            "average_price": avg_price,
            "trade_value": trade_value,
            "orderid": trade.get("norenordno", ""),
            "timestamp": trade.get("norentm", ""),
        }
        transformed_data.append(transformed_trade)
    return transformed_data


def map_position_data(position_data):
    """
    Processes and modifies a list of position dictionaries based on specific conditions.

    Parameters:
    - position_data: A list of dictionaries, where each dictionary represents a position.

    Returns:
    - The modified position_data with updated 'tradingsymbol' and 'product' fields.
    """
    if position_data is None or (
        isinstance(position_data, dict) and position_data.get("stat") == "Not_Ok"
    ):
        _log_unavailable_book(position_data, "position book")
        position_data = {}  # or set it to an empty list if it's supposed to be a list
    else:
        position_data = position_data

    if position_data:
        for order in position_data:
            # Extract the instrument_token and exchange for the current order
            symbol = order["tsym"]
            exchange = order["exch"]

            # Use the get_symbol function to fetch the symbol from the database
            symbol_from_db = get_oa_symbol(symbol, exchange)

            # Product is independent of the symbol lookup: normalise it either way.
            _normalise_product(order)

            # Check if a symbol was found; if so, update the trading_symbol in the current order
            if symbol_from_db:
                order["tsym"] = symbol_from_db
            else:
                logger.warning(
                    f"Unable to find the symbol {symbol} and exchange {exchange}. Keeping original trading symbol."
                )

    return position_data


def transform_positions_data(positions_data):
    """
    Transforms position data for display in the positions page.

    Parameters:
    - positions_data: A list of dictionaries with position data

    Returns:
    - A list of transformed position dictionaries with calculated P&L fields
    """
    transformed_data = []
    for position in positions_data:
        # Calculate P&L using broker-provided values
        realized_pnl = float(position.get("rpnl", 0))
        unrealized_pnl = float(position.get("urmtom", 0))

        # Fallback calculation if broker values aren't available
        if unrealized_pnl == 0 and float(position.get("netqty", 0)) != 0:
            price_factor = float(position.get("prcftr", 1))
            ltp = float(position.get("lp", 0))
            avg_price = float(position.get("netavgprc", 0))
            quantity = float(position.get("netqty", 0))
            unrealized_pnl = (ltp - avg_price) * quantity * price_factor

        # Calculate total P&L (realized + unrealized)
        total_pnl = realized_pnl + unrealized_pnl

        transformed_position = {
            "symbol": position.get("tsym", ""),
            "exchange": position.get("exch", ""),
            "product": position.get("prd", ""),
            "quantity": position.get("netqty", 0),
            "average_price": position.get("netavgprc", 0.0),
            "realized_pnl": realized_pnl,
            "unrealized_pnl": unrealized_pnl,
            "ltp": position.get("lp", 0.0),
            "pnl": round(total_pnl, 2),  # Combined P&L for display in positions table
        }
        transformed_data.append(transformed_position)
    return transformed_data


def map_portfolio_data(portfolio_data):
    """
    Processes and modifies a list of Portfolio dictionaries based on specific conditions and
    ensures both holdings and totalholding parts are transmitted in a single response.

    Parameters:
    - portfolio_data: A list of dictionaries, where each dictionary represents portfolio information.

    Returns:
    - The modified portfolio_data with 'product' fields changed for 'holdings' and 'totalholding' included.
    """
    # Check if 'portfolio_data' is a list
    if not portfolio_data or not isinstance(portfolio_data, list):
        logger.info("No data available or incorrect data format.")
        return []

    # Iterate over the portfolio_data list and process each entry
    for portfolio in portfolio_data:
        # Ensure 'stat' is 'Ok' before proceeding
        if portfolio.get("stat") != "Ok":
            logger.info(f"Error: {portfolio.get('emsg', 'Unknown error occurred.')}")
            continue

        # Process the 'exch_tsym' list inside each portfolio entry
        for exch_tsym in portfolio.get("exch_tsym", []):
            symbol = exch_tsym.get("tsym", "")
            exchange = exch_tsym.get("exch", "")

            # Replace 'get_oa_symbol' function with your actual symbol fetching logic
            symbol_from_db = get_oa_symbol(symbol, exchange)

            if symbol_from_db:
                exch_tsym["tsym"] = symbol_from_db
            else:
                logger.info(
                    f"Flattrade Portfolio - Product Value for {symbol} Not Found or Changed."
                )

    return portfolio_data


def calculate_portfolio_statistics(holdings_data):
    totalholdingvalue = 0
    totalinvvalue = 0
    totalprofitandloss = 0
    totalpnlpercentage = 0

    # Check if the data is valid or contains an error
    if not holdings_data or not isinstance(holdings_data, list):
        logger.info("Error: Invalid or missing holdings data.")
        return {
            "totalholdingvalue": totalholdingvalue,
            "totalinvvalue": totalinvvalue,
            "totalprofitandloss": totalprofitandloss,
            "totalpnlpercentage": totalpnlpercentage,
        }

    # Iterate over the list of holdings
    for holding in holdings_data:
        # Ensure 'stat' is 'Ok' before proceeding
        if holding.get("stat") != "Ok":
            logger.info(f"Error: {holding.get('emsg', 'Unknown error occurred.')}")
            continue

        # Filter out the NSE entry and ignore BSE for the same symbol
        nse_entry = next(
            (exch for exch in holding.get("exch_tsym", []) if exch.get("exch") == "NSE"), None
        )
        if not nse_entry:
            continue  # Skip if no NSE entry is found

        # Process only the NSE entry
        # Using npoadqty as per Flattrade documentation for Non Poa display quantity
        quantity = float(holding.get("holdqty", 0)) + max(
            float(holding.get("npoadqty", 0)), float(holding.get("dpqty", 0))
        )
        upload_price = float(holding.get("upldprc", 0))
        market_price = float(
            nse_entry.get("upldprc", 0)
        )  # Assuming 'pp' is the market price for NSE

        # Calculate investment value and holding value for NSE
        inv_value = quantity * upload_price
        holding_value = quantity * upload_price
        profit_and_loss = holding_value - inv_value
        pnl_percentage = (profit_and_loss / inv_value) * 100 if inv_value != 0 else 0

        # Accumulate the totals
        # totalholdingvalue += holding_value
        totalinvvalue += inv_value
        totalprofitandloss += profit_and_loss

        # Valuation formula from API, using upload_price (cost price) as LTP is not available from this endpoint.
        # This calculates the cost valuation of these quantities.
        holdqty = float(holding.get("holdqty", 0))
        btstqty = float(holding.get("btstqty", 0))
        brkcolqty = float(holding.get("brkcolqty", 0))
        unplgdqty = float(holding.get("unplgdqty", 0))
        benqty = float(holding.get("benqty", 0))
        # Using npoadqty as per Flattrade documentation
        npoadqty_val = float(
            holding.get("npoadqty", 0)
        )  # Renamed to avoid conflict with loop variable if any
        dpqty = float(holding.get("dpqty", 0))
        usedqty = float(holding.get("usedqty", 0))

        # Current P&L calculation uses upload_price for both cost and current value, resulting in 0 P&L.
        # True P&L requires LTP (Last Traded Price).
        # inv_value = quantity * upload_price (already calculated)
        # current_market_value_of_holding = quantity * LTP (LTP is missing)
        # profit_and_loss = current_market_value_of_holding - inv_value

        # The existing profit_and_loss calculation (holding_value - inv_value) where both use upload_price correctly results in 0.
        # This is a cost-based P&L, which is 0 until sold or if current price differs.

        valuation = (
            (btstqty + holdqty + brkcolqty + unplgdqty + benqty + max(npoadqty_val, dpqty))
            - usedqty
        ) * upload_price
        # logger.info(f"test valuation :{npoadqty_val}")
        # logger.info(f"test valuation :{upload_price}")
        # Accumulate total valuation
        totalholdingvalue += valuation

    # Calculate overall P&L percentage
    totalpnlpercentage = (totalprofitandloss / totalinvvalue) * 100 if totalinvvalue != 0 else 0

    return {
        "totalholdingvalue": totalholdingvalue,
        "totalinvvalue": totalinvvalue,
        "totalprofitandloss": totalprofitandloss,
        "totalpnlpercentage": totalpnlpercentage,
    }


def transform_holdings_data(holdings_data):
    transformed_data = []
    if isinstance(holdings_data, list):
        for holding in holdings_data:
            # Filter out only NSE exchange
            nse_entries = [
                exch for exch in holding.get("exch_tsym", []) if exch.get("exch") == "NSE"
            ]
            for exch_tsym in nse_entries:
                transformed_position = {
                    "symbol": exch_tsym.get("tsym", ""),
                    "exchange": exch_tsym.get("exch", ""),
                    # Using npoadqty as per Flattrade documentation
                    "quantity": int(holding.get("holdqty", 0))
                    + max(int(holding.get("npoadqty", 0)), int(holding.get("dpqty", 0))),
                    "product": exch_tsym.get("product", "CNC"),
                    # P&L calculation here will be 0 as LTP is not available.
                    # Using upload_price as a placeholder for current price for this calculation.
                    "avg_price": float(holding.get("upldprc", 0.0)),
                    "pnl": 0.0,  # (LTP - avg_price) * quantity; LTP is missing, so P&L is effectively 0 for now
                    "pnlpercent": 0.0,  # (pnl / (avg_price * quantity)) * 100 if avg_price and quantity are not 0
                }
                transformed_data.append(transformed_position)
    return transformed_data


# ===== BEGIN OpenAlgo fork addition: per-fill reader for the discretionary ledger =====
# Additive and self-contained: nothing above this line is used or changed by it, so an
# upstream merge of this file stays small. The generic ledger service discovers these two
# names with getattr() (see services/discretionary_ledger_service.py for the contract).
#
# Why not map_trade_data/transform_tradebook_data: they keep one row per TradeBook row but
# fill the quantity from the ORDER ("qty") and the price from the order average ("avgprc"),
# so a 23+2 partial fill of a 25 order appears as two rows of 25. The per-fill fields
# flid / flqty / flprc / fltm are only read here. Order-level qty / avgprc / prc / norentm
# are never substituted for a missing per-fill field: such a row is unverifiable and skipped.
#
# FIELD NAMES (Flattrade TradeBook): flid, fltm (dd-mm-YYYY hh:mm:ss; a 1980 date is the
# "missing" placeholder), flqty, flprc, norenordno, uid, actid, exch, tsym, prd, trantype.
# The raw broker product code (I / C / M) is not stored: the ledger keeps the OpenAlgo
# product name (MIS / CNC / NRML), which needs no schema change.

# Flattrade clears tokens around this window (IST, (hour, minute) start inclusive, end
# exclusive); the ledger does not sync inside it. Optional attribute: other brokers omit it.
SYNC_SKIP_WINDOW = ((5, 0), (6, 0))

_FILL_PRODUCTS = (
    # (exchanges or None for any, raw product code, OpenAlgo product) - as in map_trade_data
    (("NSE", "BSE"), "C", "CNC"),
    (None, "I", "MIS"),
    (("NFO", "MCX", "BFO", "CDS"), "M", "NRML"),
)


class FillSkipCount(int):
    """Skipped-row count that is an int (total) and also says why rows were skipped.

    Equal to the total, so callers that only want a number keep working. Attributes:
    missing_fields (broker data missing or unusable), symbol_unmapped (no OpenAlgo symbol,
    e.g. master contract missing or stale), product_unmapped (no OpenAlgo product name).
    ``unmapped`` = symbol_unmapped + product_unmapped (rows the mapping layer lost).
    """

    def __new__(cls, missing_fields=0, symbol_unmapped=0, product_unmapped=0):
        obj = super().__new__(cls, missing_fields + symbol_unmapped + product_unmapped)
        obj.missing_fields = missing_fields
        obj.symbol_unmapped = symbol_unmapped
        obj.product_unmapped = product_unmapped
        obj.unmapped = symbol_unmapped + product_unmapped
        return obj


class FlattradeTradeBookError(Exception):
    """The TradeBook response was an error. ``is_auth_error`` marks a rejected session."""

    def __init__(self, message, is_auth_error=False):
        super().__init__(message)
        self.is_auth_error = is_auth_error


def _fill_rows(raw_response):
    """Rows of a raw TradeBook response. An empty book is {"stat": "Not_Ok", "emsg": "no data"}."""
    if isinstance(raw_response, list):
        return [r for r in raw_response if isinstance(r, dict)]
    if isinstance(raw_response, dict):
        emsg = str(raw_response.get("emsg", "") or "")
        low = emsg.lower()
        if raw_response.get("stat") == "Not_Ok" and "no data" in low:
            return []
        if "session" in low or ("invalid" in low and "jkey" in low) or "not logged" in low:
            raise FlattradeTradeBookError("Flattrade session rejected", is_auth_error=True)
        raise FlattradeTradeBookError(f"Flattrade TradeBook error: {emsg[:120]}")
    raise FlattradeTradeBookError("Flattrade TradeBook: unexpected response type")


def _fill_time(value):
    """Parse fltm; None when missing or the 1980 placeholder."""
    from datetime import datetime

    try:
        dt = datetime.strptime(str(value or "").strip(), "%d-%m-%Y %H:%M:%S")
    except ValueError:
        return None
    return None if dt.year <= 1980 else dt


def _fill_number(value):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _fill_product(exchange, code):
    for exchanges, raw_code, openalgo_product in _FILL_PRODUCTS:
        if code == raw_code and (exchanges is None or exchange in exchanges):
            return openalgo_product
    return None


def map_trade_fills(raw_response, default_account=""):
    """Map a raw TradeBook response to per-fill dicts. Returns (fills, skipped).

    ``skipped`` is a FillSkipCount: an int (total skipped rows) with per-reason attributes
    (missing_fields / symbol_unmapped / product_unmapped / unmapped). Pure: the input rows are not modified and nothing is fetched. Raises
    FlattradeTradeBookError for an error response (``is_auth_error`` for a dead session).
    A row is skipped and counted when flid, flqty (>0), flprc (>0) or a valid fltm is missing,
    when the side, exchange or symbol is unusable, when the symbol has no OpenAlgo mapping
    (never stored under the raw broker symbol) or the product code has no OpenAlgo name.
    ``account`` is actid, else uid; a row with neither is skipped and counted under
    missing_fields (``default_account`` is accepted for the contract but never used: the
    account is never guessed). Prices stay unrounded floats.
    """
    import hashlib

    fills = []
    missing_fields = 0
    symbol_unmapped = 0
    product_unmapped = 0
    for row in _fill_rows(raw_response):
        side = {"B": "BUY", "S": "SELL"}.get(str(row.get("trantype", "")).strip().upper())
        fill_id = str(row.get("flid", "") or "").strip()
        fill_time = _fill_time(row.get("fltm"))
        qty = _fill_number(row.get("flqty"))
        price = _fill_number(row.get("flprc"))
        exchange = str(row.get("exch", "") or "").strip()
        broker_symbol = str(row.get("tsym", "") or "").strip()
        account = str(row.get("actid") or row.get("uid") or "").strip()
        if (
            side is None
            or not fill_id
            or fill_time is None
            or qty is None
            or qty <= 0
            or price is None
            or price <= 0
            or not exchange
            or not broker_symbol
            or not account
        ):
            missing_fields += 1
            continue
        symbol = get_oa_symbol(broker_symbol, exchange)
        if not symbol:
            symbol_unmapped += 1
            continue
        product = _fill_product(exchange, str(row.get("prd", "") or "").strip())
        if product is None:
            product_unmapped += 1
            continue
        raw_hash = hashlib.sha256(
            json.dumps(row, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        fills.append(
            {
                "account": account,
                "order_id": str(row.get("norenordno", "") or "").strip(),
                "fill_id": fill_id,
                "symbol": symbol,
                "exchange": exchange,
                "product": product,
                "side": side,
                "qty": qty,
                "price": price,
                "fill_time": fill_time,
                "raw_hash": raw_hash,
            }
        )
    # No log line here: the ledger service logs one warning per sync with these counts.
    return fills, FillSkipCount(missing_fields, symbol_unmapped, product_unmapped)


_ORDER_SOURCE_FIELDS = (
    "remarks",
    "ordersource",
    "status",
    "norentm",
    "src_uid",
    "uid",
    "actid",
    "algo_name",
    "snonum",
)


def map_order_sources(raw_response):
    """Per-order source fields of a raw OrderBook (or TradeBook) response, keyed by order id.

    Returns {norenordno: {"remarks", "ordersource", "status", "norentm", "src_uid", "uid",
    "actid", "algo_name", "snonum"}}; a field the row lacks (or leaves blank) is None. Read-only
    and pure: nothing is fetched and the input is not modified. ``remarks`` is returned raw for
    the caller to parse; it may be a broker-generated note. ``src_uid`` / ``uid`` / ``actid`` /
    ``algo_name`` / ``snonum`` feed the system-order check (utils.order_source_tag.system_marker)
    and must never be stored or logged by the caller. An empty book ("no data") is {}; an error response raises FlattradeTradeBookError
    (``is_auth_error`` for a dead session), exactly like map_trade_fills. A row without an order
    id is ignored. When an order id repeats (a TradeBook has one row per fill), the first
    non-blank value of each field is kept.
    """

    def text(row, key):
        value = row.get(key)
        if value is None:
            return None
        value = str(value).strip()
        return value or None

    out = {}
    for row in _fill_rows(raw_response):
        oid = text(row, "norenordno")
        if not oid:
            continue
        entry = out.setdefault(oid, dict.fromkeys(_ORDER_SOURCE_FIELDS))
        for key in entry:
            if entry[key] is None:
                entry[key] = text(row, key)
    return out


# ===== END OpenAlgo fork addition =====
