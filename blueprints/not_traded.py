"""Not Traded Signals blueprint.

Lists, at /logs/not-traded, the signals of one day that did NOT become a successful trade,
in Sandbox and in Live alike (no mode filter; each row carries its trades.db trade_mode): the ones the engine declined before sending an order (status DECLINED) and the orders
that failed (TIMEOUT, REJECTED, ERROR). Read-only over signal_engine/data/trades.db, opened
with SQLite's read-only mode. The engine writes that file; the breakingtrade poller adds the
BREAKINGTRADE-TAIL pre-trade skips there too (stage "tail_watch", same DECLINED row). Session-authed,
UI-only.

Genuine duplicates are grouped (see group_rows); everything else stays one row per signal.
"""

import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from flask import Blueprint, jsonify, request

from limiter import limiter
from signal_engine.ops.model import now_ist
from utils.logging import get_logger
from utils.session import check_session_validity

logger = get_logger(__name__)

not_traded_bp = Blueprint("not_traded_bp", __name__, url_prefix="/")

NOT_TRADED_READ_LIMIT = os.getenv("NOT_TRADED_READ_LIMIT", "60 per minute")

TRADES_DB = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "signal_engine",
    "data",
    "trades.db",
)

DECLINED = "DECLINED"
SUCCESS = "SUCCESS"
FAILURES = ("TIMEOUT", "REJECTED", "ERROR")
NOT_TRADED_STATUSES = (DECLINED, *FAILURES)
#: Most rows read for one day. A day above it is cut and the response says so.
ROW_LIMIT = 500
#: Two rows are one genuine duplicate only inside this window from the group's first row. It is
#: the engine validator's own duplicate window ("Duplicate signal within 60s").
DUPLICATE_WINDOW_SECONDS = 60
#: A stored message is shown up to this many characters.
DETAIL_LIMIT = 300

_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_STAGE = re.compile(r"^\[([^\]]+)\]\s*(.*)$", re.S)
_REQUIRED_COLUMNS = {
    "id",
    "strategy",
    "direction",
    "symbol",
    "entry",
    "sl",
    "tp",
    "status",
    "message",
    "received_at",
}
#: Attempts and pause when the engine holds the write lock. The wait happens in Python, never
#: inside SQLite, so a green thread is not parked in C (see CLAUDE.md, eventlet rules).
_LOCK_RETRIES = 6
_LOCK_PAUSE = 0.1

# ---- reason labels (the one place that turns a stored reason into trader wording) ------------

CAT_RR = "Reward to risk too low"
CAT_STOP = "Stop too close to entry"
CAT_DUPLICATE = "Duplicate signal"
CAT_BLOCKED = "Symbol blocked"
CAT_LIMIT = "Position or risk limit"
CAT_HELD = "Already holding"
CAT_SIZING = "Could not size the order"
CAT_SUPERSEDED = "Another version is in charge"
CAT_CAPITAL = "Capital or margin"
CAT_PAUSED = "Entries paused"
CAT_LATE = "Signal too late"
CAT_EXIT = "Exit not applicable"
CAT_MODE = "Wrong channel mode"
CAT_POLICY = "Entry rules"
CAT_UNCONFIRMED = "Earlier order unsettled"
CAT_NOT_CONFIRMED = "Order not confirmed"
CAT_REJECTED = "Order rejected"
CAT_FAILED = "Order failed"
CAT_OTHER = "Other"
CAT_UNRECORDED = "Reason not recorded"

#: (stage pattern, text pattern or None, category, text template using the text pattern's groups).
#: Order matters: the first match wins. A known stage whose text matches no row keeps the stage's
#: category and shows the stored text as written.
_RULES: tuple[tuple[str, str | None, str, str], ...] = (
    (
        r"validator(:.*)?",
        r"R:R ([\d.]+) below minimum ([\d.]+)",
        CAT_RR,
        "Reward to risk too low ({0}, minimum {1})",
    ),
    (
        r"validator(:.*)?",
        r"Duplicate signal within (\d+)s",
        CAT_DUPLICATE,
        "Same signal arrived again within {0} seconds",
    ),
    (
        r"validator(:.*)?",
        r"SL distance ([\d.]+%) below minimum ([\d.]+%)",
        CAT_STOP,
        "Stop loss too close to the entry price ({0}, minimum {1})",
    ),
    (
        r"validator(:.*)?",
        r"(\S+) is blacklisted",
        CAT_BLOCKED,
        "{0} is on the blocked list",
    ),
    (
        r"risk_gates",
        r"Max positions \((\d+)/(\d+)\)",
        CAT_LIMIT,
        "Position limit reached ({0} of {1} in use)",
    ),
    (r"risk_gates", r"symbol already held", CAT_HELD, "Already holding this symbol"),
    (r"risk_gates", r"symbol concentration limit", CAT_LIMIT, "Too much exposure to one symbol"),
    (r"risk_gates", r"sector concentration limit", CAT_LIMIT, "Too much exposure to one sector"),
    (
        r"risk_gates",
        r"Daily loss limit hit \(([\d,.]+) >= ([\d,.]+)\)",
        CAT_LIMIT,
        "Daily loss limit reached (loss {0}, limit {1})",
    ),
    (
        r"sizing",
        r"entry price too high for risk budget",
        CAT_SIZING,
        "Could not size the order: the price is too high for the risk budget",
    ),
    (
        r"sizing",
        r"entry ([\d.]+) is below the strategy's minimum price ([\d.]+)",
        CAT_SIZING,
        "Price below the strategy minimum (entry {0}, minimum {1})",
    ),
    (r"sizing", None, CAT_SIZING, "Could not size the order"),
    (
        r"superseded",
        r"exit for a superseded",
        CAT_SUPERSEDED,
        "Exit for an old signal tag, and no position is held for it",
    ),
    (
        r"superseded",
        r"sole execution source",
        CAT_SUPERSEDED,
        "The Python version of the strategy trades this symbol, so this alert was skipped",
    ),
    (
        r"symbol_rules",
        r"(\S+) is on broker MIS reject list",
        CAT_BLOCKED,
        "{0}: the broker does not accept intraday (MIS) orders on it",
    ),
    (
        r"symbol_rules",
        r"(\S+) is T2T",
        CAT_BLOCKED,
        "{0} is a trade-for-trade stock, so intraday (MIS) is not allowed",
    ),
    (r"symbol_rules", None, CAT_BLOCKED, "Symbol blocked by the broker or strategy rules"),
    (
        r"capital",
        r"capital fetch failed",
        CAT_CAPITAL,
        "Account capital could not be read, or was zero",
    ),
    (r"capital", r"Insufficient capital", CAT_CAPITAL, "Not enough capital for a new entry"),
    (r"capital", None, CAT_CAPITAL, "Capital check did not pass"),
    (r"margin", r"Margin API failed", CAT_CAPITAL, "Margin could not be checked"),
    (r"margin", None, CAT_CAPITAL, "Not enough margin for this order"),
    (r"sandbox_margin", None, CAT_CAPITAL, "The Sandbox has too little margin left for this order"),
    (r"stale", None, CAT_LATE, "Signal arrived too late"),
    (r"late_exit", None, CAT_EXIT, "Exit alert belongs to an earlier position"),
    (r"time_exit", None, CAT_LATE, "New entries are closed after the time exit"),
    (r"halted", None, CAT_PAUSED, "Entries were paused"),
    (r"channel_phase", r"stale by", CAT_LATE, "Signal arrived too late"),
    (r"channel_phase", None, CAT_MODE, "Channel is for the other mode (Sandbox or Live)"),
    (
        r"trade_policy",
        r"POSITION_OPEN: (\S+) already has a position",
        CAT_HELD,
        "{0} already has an open position",
    ),
    (
        r"trade_policy",
        r"could not be read",
        CAT_POLICY,
        "Today's entries could not be read, so this entry was skipped",
    ),
    (r"trade_policy", None, CAT_POLICY, "Entry rules did not allow this entry"),
    # BREAKINGTRADE-TAIL pre-trade skips, written by the breakingtrade poller (tail_watch.py) as
    # "[tail_watch] TPO <letter> <buy|sell> tail: <reason>".
    (
        r"tail_watch",
        r"TPO ([A-Z]) \w+ tail: late: seen (\d+) min",
        CAT_LATE,
        "TPO {0} tail seen {1} minutes after its period closed",
    ),
    (
        r"tail_watch",
        r"TPO ([A-Z]) \w+ tail: expired",
        CAT_LATE,
        "TPO {0} tail could not be checked before the 12:00 entry cutoff",
    ),
    (
        r"tail_watch",
        r"TPO ([A-Z]) \w+ tail: (?:price|entry) ([\d.]+) outside the band",
        CAT_POLICY,
        "TPO {0} tail: price {1} outside the strategy's price band",
    ),
    (
        r"tail_watch",
        r"TPO ([A-Z]) \w+ tail: multi-letter tail (\[[^\]]*\])",
        CAT_POLICY,
        "Tail spans more than one TPO period {1}",
    ),
    (
        r"tail_watch",
        r"TPO ([A-Z]) \w+ tail: buy and sell tail",
        CAT_POLICY,
        "Buy and sell tail on the same TPO period ({0})",
    ),
    (
        r"tail_watch",
        r"TPO ([A-Z]) \w+ tail: stop distance ([\d.]+%) below minimum ([\d.]+%)",
        CAT_STOP,
        "TPO {0} tail: stop too close to the entry ({1}, minimum {2})",
    ),
    (
        r"tail_watch",
        r"TPO ([A-Z]) \w+ tail: zero risk",
        CAT_STOP,
        "TPO {0} tail: the TPO close sits on the stop",
    ),
    (
        r"tail_watch",
        r"TPO ([A-Z]) \w+ tail: no live quote",
        CAT_POLICY,
        "TPO {0} tail: no live price to check the entry against",
    ),
    (
        r"tail_watch",
        r"TPO ([A-Z]) \w+ tail: price ([\d.]+) already past (SL|TP1)",
        CAT_LATE,
        "TPO {0} tail: price {1} had already passed the {2}",
    ),
    (r"tail_watch", None, CAT_POLICY, "Tail entry rules did not allow this entry"),
    (
        r"unconfirmed_order",
        None,
        CAT_UNCONFIRMED,
        "An earlier order for this stock was still settling. Check the position",
    ),
)
_COMPILED = tuple(
    (re.compile(stage + r"\Z"), re.compile(text) if text else None, cat, tmpl)
    for stage, text, cat, tmpl in _RULES
)

#: Plain wording for an order that was sent and did not end in a trade.
_FAILURE_LABEL = {
    "TIMEOUT": (
        CAT_NOT_CONFIRMED,
        "Order was not confirmed. Check the orderbook before sending it again",
    ),
    "REJECTED": (CAT_REJECTED, "Order was rejected"),
    "ERROR": (CAT_FAILED, "Order could not be sent"),
}


def _clean(text: str | None) -> str:
    """Stored text on one line, without control characters, cut to DETAIL_LIMIT."""
    flat = re.sub(
        r"\s+", " ", "".join(c if c.isprintable() or c in "\r\n\t" else " " for c in text or "")
    )
    flat = flat.strip()
    return flat if len(flat) <= DETAIL_LIMIT else flat[: DETAIL_LIMIT - 3].rstrip() + "..."


def label_reason(status: str, message: str | None) -> dict:
    """{category, reason, detail} for one stored row.

    `reason` is the trader wording and `detail` is the stored text (cleaned, cut), shown beside
    it so nothing is hidden. A failure with a stored broker message keeps that message as detail.
    An empty message is "Reason not recorded"; a stage this table does not know shows the stored
    text with the category "Other".
    """
    detail = _clean(message)
    if status in _FAILURE_LABEL:
        category, reason = _FAILURE_LABEL[status]
        return {"category": category, "reason": reason, "detail": detail}
    if not detail:
        return {"category": CAT_UNRECORDED, "reason": "Reason not recorded", "detail": ""}
    match = _STAGE.match(message or "")
    if not match:
        return {"category": CAT_OTHER, "reason": detail, "detail": detail}
    stage, text = match.group(1).strip(), match.group(2).strip()
    known = False
    for stage_re, text_re, category, template in _COMPILED:
        if not stage_re.match(stage):
            continue
        known = True
        if text_re is None:
            return {"category": category, "reason": template, "detail": detail}
        found = text_re.search(text)
        if found:
            return {
                "category": category,
                "reason": template.format(*found.groups()),
                "detail": detail,
            }
    if known:
        # A known stage with wording this table has not seen: keep the stored text as written.
        category = next(c for s, _t, c, _m in _COMPILED if s.match(stage))
        return {"category": category, "reason": _clean(text) or detail, "detail": detail}
    return {"category": CAT_OTHER, "reason": detail, "detail": detail}


# ---- reading ---------------------------------------------------------------------------------


def _unavailable(code: str) -> dict:
    return {
        "available": False,
        "unavailable_reason": code,
        "rows": [],
        "counts": {},
        "strategies": [],
        "truncated": False,
    }


def read_day(
    day: str,
    path: str | None = None,
    strategy: str | None = None,
    statuses: tuple[str, ...] = NOT_TRADED_STATUSES,
    row_limit: int = ROW_LIMIT,
) -> dict:
    """The not-traded rows of one day, read-only, plus the counts the totals line needs.

    Returns {available, unavailable_reason, rows, counts, strategies, truncated}. `counts` is
    {status: rows} for DECLINED, TIMEOUT, REJECTED, ERROR and SUCCESS on that day (for the
    strategy when one is given), all from the same table and day. `rows` are the raw rows of
    `statuses`, oldest first, at most `row_limit`. A missing file, a missing table or an unreadable
    file gives available False and no rows; it never raises. The path is read when called.
    """
    path = path or TRADES_DB
    if not os.path.isfile(path):
        return _unavailable("missing_file")
    for attempt in range(_LOCK_RETRIES):
        try:
            return _read_day_once(day, path, strategy, statuses, row_limit)
        except _MissingTable:
            return _unavailable("missing_table")
        except sqlite3.Error as exc:
            busy = "locked" in str(exc).lower() or "busy" in str(exc).lower()
            if busy and attempt < _LOCK_RETRIES - 1:
                time.sleep(_LOCK_PAUSE * (attempt + 1))
                continue
            logger.exception("Could not read the signals table for the Not Traded page")
            return _unavailable("unreadable")
    return _unavailable("unreadable")


class _MissingTable(Exception):
    pass


def _read_day_once(day, path, strategy, statuses, row_limit) -> dict:
    uri = Path(path).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as conn:
        conn.execute("PRAGMA query_only = ON")
        columns = {r[1] for r in conn.execute("PRAGMA table_info(trades)")}
        if not columns:
            raise _MissingTable
        if not _REQUIRED_COLUMNS <= columns:
            raise sqlite3.DatabaseError("trades table lacks expected columns")
        sig = "sig_id" if "sig_id" in columns else "NULL"
        mode = "trade_mode" if "trade_mode" in columns else "NULL"
        scope = "substr(received_at, 1, 10) = ?"
        args: list = [day]
        if strategy:
            scope += " AND strategy = ?"
            args.append(strategy)
        counted = (DECLINED, SUCCESS, *FAILURES)
        marks = ",".join("?" * len(counted))
        counts = dict.fromkeys(counted, 0)
        for status, n in conn.execute(
            f"SELECT status, count(*) FROM trades WHERE {scope} AND status IN ({marks}) "
            "GROUP BY status",
            [*args, *counted],
        ):
            counts[status] = n
        shown = tuple(s for s in statuses if s in counted)
        rows: list[dict] = []
        if shown:
            smarks = ",".join("?" * len(shown))
            cur = conn.execute(
                f"SELECT id, strategy, symbol, direction, entry, sl, tp, status, message, "
                f"received_at, {sig}, {mode} FROM trades WHERE {scope} AND status IN ({smarks}) "
                "ORDER BY received_at, id LIMIT ?",
                [*args, *shown, row_limit + 1],
            )
            names = (
                "id", "strategy", "symbol", "direction", "entry", "sl", "tp",
                "status", "message", "received_at", "sig_id", "trade_mode",
            )  # fmt: skip
            rows = [dict(zip(names, r, strict=True)) for r in cur.fetchall()]
        strategies = [
            r[0]
            for r in conn.execute(
                f"SELECT DISTINCT strategy FROM trades WHERE substr(received_at, 1, 10) = ? "
                f"AND status IN ({','.join('?' * len(NOT_TRADED_STATUSES))}) ORDER BY strategy",
                [day, *NOT_TRADED_STATUSES],
            )
            if r[0]
        ]
    truncated = len(rows) > row_limit
    return {
        "available": True,
        "unavailable_reason": None,
        "rows": rows[:row_limit],
        "counts": counts,
        "strategies": strategies,
        "truncated": truncated,
    }


# ---- grouping --------------------------------------------------------------------------------


def _parse_time(text: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(text) if text else None
    except ValueError:
        return None


def _group_key(row: dict) -> tuple:
    return (
        row.get("strategy"),
        row.get("symbol"),
        row.get("direction"),
        row.get("entry"),
        row.get("sl"),
        row.get("tp"),
        row.get("status"),
        row.get("message"),
        row.get("trade_mode"),
    )


def group_rows(rows: list[dict], window: int = DUPLICATE_WINDOW_SECONDS) -> list[dict]:
    """Group genuine duplicates and label every group; newest group first.

    Two rows are one group only when strategy, symbol, direction, entry, stop, target, status,
    stored message and trade mode are all identical AND the later row was received within `window` seconds
    of the group's FIRST row. The window does not slide, so a long chain cannot merge signals
    minutes apart. A row with an unreadable time is never grouped. Each group keeps every row id
    and sig_id, so any member can be traced.
    """
    open_groups: dict[tuple, list[dict]] = {}
    groups: list[dict] = []
    for row in sorted(rows, key=lambda r: (r.get("received_at") or "", r.get("id") or 0)):
        when = _parse_time(row.get("received_at"))
        key = _group_key(row)
        target = None
        if when is not None:
            for candidate in open_groups.get(key, []):
                if 0 <= (when - candidate["_first"]).total_seconds() <= window:
                    target = candidate
                    break
        if target is None:
            target = {"_first": when, "members": []}
            groups.append(target)
            if when is not None:
                open_groups.setdefault(key, []).append(target)
        target["members"].append(row)
    out = []
    for g in groups:
        members = g["members"]
        head = members[0]
        label = label_reason(head.get("status") or "", head.get("message"))
        out.append(
            {
                "strategy": head.get("strategy") or "",
                "symbol": head.get("symbol") or "",
                "direction": head.get("direction") or "",
                "entry": head.get("entry"),
                "sl": head.get("sl"),
                "tp": head.get("tp"),
                "status": head.get("status") or "",
                # "live", "analyze" (Sandbox) or "unknown"; "" for a database older than the column.
                "trade_mode": head.get("trade_mode") or "",
                **label,
                "count": len(members),
                "first_at": head.get("received_at"),
                "last_at": members[-1].get("received_at"),
                "ids": [m["id"] for m in members],
                "sig_ids": [m["sig_id"] for m in members if m.get("sig_id")],
            }
        )
    out.sort(key=lambda g: (g["last_at"] or "", g["ids"][-1]), reverse=True)
    return out


def day_view(
    day: str,
    path: str | None = None,
    strategy: str | None = None,
    status: str | None = None,
    include_failures: bool = True,
    row_limit: int = ROW_LIMIT,
) -> dict:
    """The payload for one day: grouped rows, totals, strategy list, availability."""
    allowed = NOT_TRADED_STATUSES if include_failures else (DECLINED,)
    wanted = tuple(s for s in allowed if status in (None, "", s))
    read = read_day(day, path, strategy or None, wanted, row_limit)
    counts = read["counts"]
    grouped = group_rows(read["rows"])
    by_status = {s: counts.get(s, 0) for s in allowed}
    return {
        "day": day,
        "available": read["available"],
        "unavailable_reason": read["unavailable_reason"],
        "rows": grouped,
        "strategies": read["strategies"],
        "truncated": read["truncated"],
        "row_limit": row_limit,
        "totals": {
            "not_traded_rows": sum(by_status.values()),
            "rows_shown": sum(g["count"] for g in grouped),
            "groups": len(grouped),
            "by_status": by_status,
            "success_rows": counts.get(SUCCESS, 0),
            # Every declined, failed and successful row of the day (and strategy, when one is
            # chosen), counted from the same table. It is the "M signals" basis.
            "signals_total": sum(counts.get(s, 0) for s in (DECLINED, SUCCESS, *FAILURES)),
        },
    }


@not_traded_bp.route("/api/ops/not-traded", methods=["GET"])
@check_session_validity
@limiter.limit(NOT_TRADED_READ_LIMIT)
def not_traded():
    try:
        day = request.args.get("day") or now_ist().strftime("%Y-%m-%d")
        try:
            if not _DAY.match(day):
                raise ValueError
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            return jsonify(
                {"status": "error", "message": "Pick a day in the form YYYY-MM-DD."}
            ), 400
        status = (request.args.get("status") or "").strip().upper() or None
        if status and status not in NOT_TRADED_STATUSES:
            return jsonify({"status": "error", "message": "Pick a status from the list."}), 400
        include = (request.args.get("include_failures") or "true").strip().lower() not in (
            "false",
            "0",
            "no",
        )
        strategy = (request.args.get("strategy") or "").strip() or None
        data = day_view(day, strategy=strategy, status=status, include_failures=include)
        return jsonify({"status": "success", "data": data}), 200
    except Exception:
        logger.exception("Could not build the Not Traded Signals page")
        return jsonify(
            {
                "status": "error",
                "message": "The signals could not be read. Refresh in a moment.",
            }
        ), 500
