"""One sample-aware verdict per strategy, from net (after charges) results only.

Pure: no I/O. The inputs are stored trades whose charges are known. A trade with an
unknown charge has no net result and is not counted, never counted as zero charges.

Rule, in order:
  1. No trade with a known charge: "Not assessed".
  2. Fewer than MIN_TRADES trades or fewer than MIN_SESSIONS traded sessions:
     "Preliminary". A small sample never earns a positive or negative word.
  3. Net expectancy above zero and net profit factor above 1 (or no losing trade): "Positive after charges".
  4. Net expectancy below zero and net profit factor below 1:
     "Negative after charges".
  5. Anything else: "No clear edge".
The thresholds are the ones the edge check already uses (30 trades over 10 sessions).
"""

from __future__ import annotations

from services import performance_stats as ps

MIN_TRADES = ps.EDGE_MIN_TRADES
MIN_SESSIONS = ps.EDGE_MIN_DAYS

NOT_ASSESSED = "not_assessed"
PRELIMINARY = "preliminary"
POSITIVE = "positive"
NEGATIVE = "negative"
NO_CLEAR_EDGE = "no_clear_edge"

_LABELS = {
    NOT_ASSESSED: "Not assessed",
    PRELIMINARY: "Preliminary",
    POSITIVE: "Positive after charges",
    NEGATIVE: "Negative after charges",
    NO_CLEAR_EDGE: "No clear edge",
}


def strategy_verdict(rows: list[dict], total_trades: int) -> dict:
    """The verdict for `rows` (trade rows with a known net, each with `trade_date` and `net`).

    `total_trades` counts every trade of the strategy, so the sample shows how many were left
    out for an unknown charge.
    """
    trades = len(rows)
    sessions = len({r["trade_date"] for r in rows})
    nets = [float(r["net"]) for r in rows]
    expectancy = sum(nets) / trades if trades else None
    pf = ps.profit_factor(nets)
    if trades == 0:
        state = NOT_ASSESSED
    elif trades < MIN_TRADES or sessions < MIN_SESSIONS:
        state = PRELIMINARY
    elif expectancy is not None and expectancy > 0 and (pf is None or pf > 1):
        state = POSITIVE  # pf is None only when no trade lost money
    elif expectancy is not None and expectancy < 0 and (pf is None or pf < 1):
        state = NEGATIVE
    else:
        state = NO_CLEAR_EDGE
    return {
        "state": state,
        "label": _LABELS[state],
        "trades": trades,
        "trades_total": int(total_trades),
        "sessions": sessions,
        "min_trades": MIN_TRADES,
        "min_sessions": MIN_SESSIONS,
    }
