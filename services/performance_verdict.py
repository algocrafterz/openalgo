"""One sample-aware verdict per strategy, from net (after charges) results only.

Pure: no I/O. The inputs are stored trades whose charges are known. A trade with an
unknown charge has no net result and is not counted, never counted as zero charges.

The verdict judges the trades `assessable()` keeps: a known charge, and a strategy-session that
is neither incomplete (executions missing) nor policy-allocated (D8). Money totals keep every
trade; only the verdict and the edge check leave those sessions out, and the counts say so.

Rule, in order:
  1. No assessable trade: "Not assessed".
  2. Fewer than MIN_TRADES trades or fewer than MIN_SESSIONS traded sessions:
     "Preliminary". A small sample never earns a positive or negative word.
  3. The edge check (performance_stats.edge_stats on the same trades) supports a positive
     average: "Positive after charges".
  4. The edge check supports a negative average: "Negative after charges".
  5. Anything else, including an inconclusive edge check: "No clear edge".
The thresholds are the ones the edge check already uses (30 trades over 10 sessions).
"""

from __future__ import annotations

from services import performance_stats as ps

MIN_TRADES = ps.EDGE_MIN_TRADES
MIN_SESSIONS = ps.EDGE_MIN_DAYS

#: What `sessions` counts. The data-quality banner counts every strategy session with a fill,
#: and validation and grading count the market sessions in the window: three counts, each named.
SESSIONS_DEFINITION = "traded sessions: distinct trade dates of the assessed trades"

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

# Why a trade is left out of the verdict and the edge check.
EXCLUDED_UNKNOWN_CHARGE = "unknown_charge"
EXCLUDED_INCOMPLETE = "incomplete_session"
EXCLUDED_POLICY = "policy_allocated_session"
POLICY_BASIS = "rule-attributed-policy"  # fill_accounting.reliability attribution_basis


def exclusion(trade: dict) -> str | None:
    """Why `trade` is left out of the verdict, or None. A strategy-session's own labels come
    first (incomplete, then policy-allocated); then an unknown charge. Rows without session
    labels (strategy book, live) are never excluded for their session."""
    if trade.get("session_executions_complete") is False:
        return EXCLUDED_INCOMPLETE
    if trade.get("session_attribution_basis") == POLICY_BASIS:
        return EXCLUDED_POLICY
    if trade.get("cost") is None:
        return EXCLUDED_UNKNOWN_CHARGE
    return None


def assessable(enriched: list[dict]) -> tuple[list[dict], dict]:
    """The trades the verdict and the edge check both judge, and what was left out.

    `enriched` rows carry `cost` (None when unknown). The counts: trades per reason, and the
    strategy-sessions (strategy, date) left out as incomplete or policy-allocated.
    """
    kept: list[dict] = []
    trades: dict[str, int] = dict.fromkeys(
        (EXCLUDED_UNKNOWN_CHARGE, EXCLUDED_INCOMPLETE, EXCLUDED_POLICY), 0
    )
    sessions: dict[str, set] = {EXCLUDED_INCOMPLETE: set(), EXCLUDED_POLICY: set()}
    for t in enriched:
        why = exclusion(t)
        if why is None:
            kept.append(t)
            continue
        trades[why] += 1
        if why in sessions:
            sessions[why].add((t.get("strategy"), t.get("trade_date")))
    return kept, {
        "unknown_charge_trades": trades[EXCLUDED_UNKNOWN_CHARGE],
        "incomplete_session_trades": trades[EXCLUDED_INCOMPLETE],
        "policy_allocated_session_trades": trades[EXCLUDED_POLICY],
        "incomplete_sessions": len(sessions[EXCLUDED_INCOMPLETE]),
        "policy_allocated_sessions": len(sessions[EXCLUDED_POLICY]),
    }


def strategy_verdict(
    rows: list[dict],
    total_trades: int,
    edge_verdict: str | None,
    excluded: dict | None = None,
) -> dict:
    """The verdict for `rows` (assessable trade rows, each with `trade_date` and `net`).

    `edge_verdict` is edge_stats' verdict over exactly these rows; None (not run) can never give
    Positive or Negative. `total_trades` counts every trade of the strategy and `excluded` (from
    assessable) says why the others were left out.
    """
    trades = len(rows)
    sessions = len({r["trade_date"] for r in rows})
    if trades == 0:
        state = NOT_ASSESSED
    elif trades < MIN_TRADES or sessions < MIN_SESSIONS:
        state = PRELIMINARY
    elif edge_verdict == ps.VERDICT_SUPPORTED:
        state = POSITIVE
    elif edge_verdict == ps.VERDICT_NEGATIVE:
        state = NEGATIVE
    else:
        state = NO_CLEAR_EDGE
    return {
        "state": state,
        "label": _LABELS[state],
        "trades": trades,
        "trades_total": int(total_trades),
        "sessions": sessions,
        "sessions_definition": SESSIONS_DEFINITION,
        "min_trades": MIN_TRADES,
        "min_sessions": MIN_SESSIONS,
        "edge_verdict": edge_verdict,
        "excluded": excluded,
    }
