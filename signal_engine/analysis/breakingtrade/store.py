"""Time-series storage of scanner snapshots, and the scan transitions between them.

WHY STORE EVERY SNAPSHOT RATHER THAN OVERWRITE ONE FILE

Two reasons, both load-bearing:

  1. THE EVENT IS THE TRANSITION, NOT THE STATE. "ZYDUSLIFE matches Breakaway Below PDL" is
     true for hours once it becomes true; alerting on it every poll is noise. "ZYDUSLIFE
     ENTERED Breakaway Below PDL at 12:31" happens once and is the thing worth acting on.
     That can only be computed by comparing a snapshot against the previous one.

  2. IT IS THE ONLY WAY TO FIND OUT WHETHER THESE SCANS ARE WORTH TRADING. The vendor
     publishes no win rate, and this repo's own assessment of it is blunt - see
     ../../strategy_library/intraday/breaking-trade/README.md: "our constraint has not been a
     shortage of signals - every intraday breakout variant tested so far has come out at or
     below break-even after costs. Buying a third-party scanner adds signal volume, not edge."
     A stored history of "scan X fired on symbol Y at time T" can be joined against subsequent
     price to measure whether it predicted anything, BEFORE any of it is wired to capital.

Plain sqlite3 rather than an ORM, matching signal_engine/engine/db.py, which is the convention inside
this subsystem.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime

import pandas as pd

from signal_engine.intake import breakingtrade_tables

_DB_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data",
    "breakingtrade.db",
)

# Columns promoted to real SQL columns because scans and later analysis filter on them; every
# other field of the row is kept verbatim in `payload` so nothing captured is ever lost, and a
# vendor adding a column does not require a migration before it can be recorded.
_INDEXED_FIELDS = [
    "sector",
    "price",
    "change_pct",
    "ib_pct",
    "opening",
    "open_type",
    "open_type_dir",
    "tail",
    "single_print",
    "poor_hl",
    "day_type",
    "day_type_dir",
    "tpo_pos",
    "tpo_pos_count",
    "tpo_pos_prev",
    "surge_x",
    "delivery_pct",
]

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS poll_data (
    captured_at TEXT NOT NULL,
    kind        TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    {" ".join(f"{name} TEXT," for name in _INDEXED_FIELDS)}
    payload     TEXT NOT NULL,
    PRIMARY KEY (captured_at, kind, symbol)
);
CREATE INDEX IF NOT EXISTS idx_poll_data_symbol ON poll_data (symbol, captured_at);
CREATE INDEX IF NOT EXISTS idx_poll_data_daytype ON poll_data (day_type, captured_at);

CREATE TABLE IF NOT EXISTS scan_hits (
    captured_at TEXT NOT NULL,
    scan        TEXT NOT NULL,
    direction   TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    is_new      INTEGER NOT NULL,
    PRIMARY KEY (captured_at, scan, symbol)
);
CREATE INDEX IF NOT EXISTS idx_scan_hits_new ON scan_hits (is_new, captured_at);

CREATE TABLE IF NOT EXISTS scan_summary (
    captured_at   TEXT PRIMARY KEY,
    rows_total    INTEGER,
    advancers     INTEGER,
    decliners     INTEGER,
    unchanged     INTEGER,
    net           INTEGER,
    bullish_hits  INTEGER,
    bearish_hits  INTEGER,
    recorded_at   TEXT
);

"""


def _connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(_DB_PATH), exist_ok=True)
    conn = sqlite3.connect(_DB_PATH, timeout=10)
    # Before the schema script: CREATE TABLE IF NOT EXISTS poll_data must not run beside an
    # unrenamed snapshots table (see signal_engine/intake/breakingtrade_tables.py).
    breakingtrade_tables.migrate(conn)
    conn.executescript(_SCHEMA)
    return conn


def _iso(moment: datetime) -> str:
    return moment.replace(second=0, microsecond=0).isoformat(sep=" ")


#: Stop-storing list (morning-only capture, 2026-12-29). The columns stay in the schema (no
#: migration) and the in-memory frames keep these fields for the scans; they are just not
#: written any more:
#:   delivery_pct      vendor removed it on 2026-11-06; the column is written NULL
#:   corporate_action  never read from storage
#:   sector, price, change_pct  payload copies of their own columns
#:   vol_g .. vol_m    the afternoon volume sessions; the poller stops at 12:16
_NOT_STORED_COLUMNS = frozenset({"delivery_pct"})
_NOT_STORED_PAYLOAD_KEYS = frozenset(
    {"delivery_pct", "corporate_action", "sector", "price", "change_pct"}
    | {f"vol_{letter}" for letter in "ghijklm"}
)
#: Payload keys that change on every poll without the table changing (our clock, the vendor's
#: age counter): ignored when deciding whether a poll repeats the previous one.
_VOLATILE_PAYLOAD_KEYS = frozenset({"poll_at", "data_age_sec"})


def _missing(value) -> bool:
    """pd.isna for scalars; a list or dict (the point-in-time keys) is never missing."""
    if isinstance(value, (list, tuple, dict)):
        return False
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _row_values(record: dict) -> list:
    return [
        None
        if field in _NOT_STORED_COLUMNS or _missing(record.get(field))
        else str(record.get(field))
        for field in _INDEXED_FIELDS
    ]


def _payload(record: dict) -> dict:
    return {
        k: (None if _missing(v) else v)
        for k, v in record.items()
        if k not in _NOT_STORED_PAYLOAD_KEYS
    }


def _signature(values: list, payload: dict) -> str:
    """What makes two stored rows the same table: the columns plus the payload without the
    volatile keys."""
    stable = {k: v for k, v in payload.items() if k not in _VOLATILE_PAYLOAD_KEYS}
    return json.dumps([values, stable], sort_keys=True, default=str)


def save_snapshot(snapshot) -> int:
    """Append one Snapshot. Re-saving the same (captured_at, kind, symbol) replaces it, so a
    re-run of the same poll is harmless rather than duplicating rows."""
    if snapshot.captured_at is None:
        raise ValueError("snapshot has no captured_at - refusing to store an undated snapshot")

    stamp = _iso(snapshot.captured_at)
    rows = []
    for record in snapshot.frame.to_dict(orient="records"):
        values = _row_values(record)
        payload = json.dumps(_payload(record), default=str)
        rows.append([stamp, snapshot.kind, record.get("symbol"), *values, payload])

    placeholders = ", ".join("?" * (3 + len(_INDEXED_FIELDS) + 1))
    columns = ", ".join(["captured_at", "kind", "symbol", *_INDEXED_FIELDS, "payload"])
    with _connect() as conn:
        conn.executemany(
            f"INSERT OR REPLACE INTO poll_data ({columns}) VALUES ({placeholders})", rows
        )
    return len(rows)


def is_duplicate_of_last(snapshot) -> bool:
    """Is this snapshot byte-identical to the most recent stored one of its kind?

    Guards against storing a session that never happened. On an exchange holiday the scanner
    still renders the previous session's table, so the clock says "trading day" while the data
    says nothing has moved. Comparing the payloads is the only reliable tell.
    """
    if snapshot.captured_at is None:
        return False
    with _connect() as conn:
        row = conn.execute(
            "SELECT captured_at FROM poll_data WHERE kind = ? AND captured_at < ? "
            "ORDER BY captured_at DESC LIMIT 1",
            (snapshot.kind, _iso(snapshot.captured_at)),
        ).fetchone()
        if not row:
            return False
        previous = conn.execute(
            f"SELECT symbol, {', '.join(_INDEXED_FIELDS)}, payload FROM poll_data "
            "WHERE kind = ? AND captured_at = ?",
            (snapshot.kind, row[0]),
        ).fetchall()

    if len(previous) != len(snapshot.frame):
        return False
    stored = {}
    for symbol, *values, payload in previous:
        try:
            stored[symbol] = _signature(list(values), json.loads(payload))
        except ValueError:
            return False
    for record in snapshot.frame.to_dict(orient="records"):
        fresh = _signature(
            _row_values(record), json.loads(json.dumps(_payload(record), default=str))
        )
        if stored.get(record.get("symbol")) != fresh:
            return False
    return True


def previous_hits(before: datetime) -> dict:
    """{scan_name: {symbols}} matched by that scan at any point EARLIER TODAY, before `before`.

    Unioned across the whole trading day rather than just the immediately preceding poll: a
    symbol that drops out of a scan for one poll and reappears later (price/volume oscillating
    right at the scan threshold) must not re-qualify as "new" and fire a duplicate alert.
    2026-09-17: comparing only against the last poll let BHARATFORG fire two duplicate
    watchlist alerts the same day (11:31 and 12:31), having dropped out of the "Neutral Day
    Resolution Up" scan at the 11:46 poll in between - the same class of problem the
    momentum-rank strategy's digest-dedup fixed for its own channel (commit ffff378fe).

    Scoped to `before`'s calendar day so a fresh trading day still starts with a clean slate.
    """
    day_start = before.replace(hour=0, minute=0, second=0, microsecond=0)
    with _connect() as conn:
        hits = conn.execute(
            "SELECT scan, symbol FROM scan_hits WHERE captured_at >= ? AND captured_at < ?",
            (_iso(day_start), _iso(before)),
        ).fetchall()

    previous: dict = {}
    for scan, symbol in hits:
        previous.setdefault(scan, set()).add(symbol)
    return previous


def has_snapshot_before(before: datetime) -> bool:
    """Whether any poll was stored earlier on `before`'s calendar day, hit or no hit."""
    day_start = before.replace(hour=0, minute=0, second=0, microsecond=0)
    with _connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM poll_data WHERE captured_at >= ? AND captured_at < ? LIMIT 1",
            (_iso(day_start), _iso(before)),
        ).fetchone()
    return row is not None


def record_hits(results, captured_at: datetime, baseline_exists: bool | None = None) -> dict:
    """Store this poll's scan matches and return {scan_name: [newly appeared symbols]}.

    "New" means the symbol was not matching that same scan earlier today. The first poll of
    the day reports nothing as new - with no baseline, everything would look like an event,
    which would fire a burst of false alerts on startup.

    `baseline_exists` says whether an earlier poll was stored today (see
    has_snapshot_before). A poll that found nothing is still a baseline: without it, the first
    poll that DOES find something after an empty morning looked like a cold start and every
    match was stored as not new (2026-10-29, 10:20). None keeps the older rule, "no hits
    earlier today", for callers that have no snapshot history (the backfill).
    """
    previous = previous_hits(captured_at)
    is_first_poll = (not previous) if baseline_exists is None else (not baseline_exists)
    stamp = _iso(captured_at)

    new_by_scan: dict = {}
    rows = []
    for result in results:
        name = result.scan.name
        if result.matches.empty:
            continue
        seen_before = previous.get(name, set())
        for symbol in result.matches["symbol"]:
            fresh = (not is_first_poll) and symbol not in seen_before
            rows.append([stamp, name, result.scan.direction, symbol, int(fresh)])
            if fresh:
                new_by_scan.setdefault(name, []).append(symbol)

    if rows:
        with _connect() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO scan_hits "
                "(captured_at, scan, direction, symbol, is_new) VALUES (?, ?, ?, ?, ?)",
                rows,
            )
    return new_by_scan


def record_scan_summary(frame, captured_at: datetime, with_hits: bool = False) -> bool:
    """Write one breadth row for a stored poll (DATA CAPTURE ONLY; never raises).

    advancers / decliners / unchanged / net come from the sign of the frame's change_pct (net =
    advancers - decliners; a row with no readable change_pct counts in rows_total only). The
    vendor's own "Advancers lead / net" figure is not in its JSON (checked on the 2026-12-31 raw
    replies), so it cannot be captured; this is our count of the same table.

    `with_hits` is True only for a poll whose scans ran and whose scan_hits are already written:
    bullish_hits / bearish_hits are then the distinct symbols with a hit of direction up / down
    at this stamp (0 when none). Otherwise they stay NULL, and a NULL never overwrites a value
    already stored for the stamp. Idempotent: the same stamp is updated in place.

    Returns True when a row was written; any failure is logged and swallowed.
    """
    try:
        stamp = _iso(captured_at)
        change = (
            pd.to_numeric(frame["change_pct"], errors="coerce")
            if "change_pct" in getattr(frame, "columns", [])
            else None
        )
        advancers = decliners = unchanged = net = None
        if change is not None:
            advancers = int((change > 0).sum())
            decliners = int((change < 0).sum())
            unchanged = int((change == 0).sum())
            net = advancers - decliners
        with closing(_connect()) as conn, conn:
            bullish = bearish = None
            if with_hits:
                counts = dict(
                    conn.execute(
                        "SELECT direction, COUNT(DISTINCT symbol) FROM scan_hits "
                        "WHERE captured_at = ? GROUP BY direction",
                        (stamp,),
                    ).fetchall()
                )
                bullish, bearish = int(counts.get("up", 0)), int(counts.get("down", 0))
            conn.execute(
                "INSERT INTO scan_summary (captured_at, rows_total, advancers, decliners, "
                "unchanged, net, bullish_hits, bearish_hits, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(captured_at) DO UPDATE SET rows_total = excluded.rows_total, "
                "advancers = excluded.advancers, decliners = excluded.decliners, "
                "unchanged = excluded.unchanged, net = excluded.net, "
                "bullish_hits = COALESCE(excluded.bullish_hits, scan_summary.bullish_hits), "
                "bearish_hits = COALESCE(excluded.bearish_hits, scan_summary.bearish_hits), "
                "recorded_at = excluded.recorded_at",
                (
                    stamp,
                    int(len(frame)),
                    advancers,
                    decliners,
                    unchanged,
                    net,
                    bullish,
                    bearish,
                    datetime.now().isoformat(sep=" ", timespec="seconds"),
                ),
            )
        return True
    except Exception as exc:  # noqa: BLE001 - capture only: never into the poll or trade path
        try:
            from loguru import logger

            logger.warning(f"scan_summary not written: {type(exc).__name__}: {exc}")
        except Exception:  # noqa: BLE001
            pass
        return False


def history(symbol: str = None, since: datetime = None) -> pd.DataFrame:
    """Stored snapshots as a DataFrame - the input for forward-testing whether a scan
    firing at time T actually preceded a favourable move."""
    query = "SELECT captured_at, kind, symbol, " + ", ".join(_INDEXED_FIELDS) + " FROM poll_data"
    clauses, params = [], []
    if symbol:
        clauses.append("symbol = ?")
        params.append(symbol.upper())
    if since:
        clauses.append("captured_at >= ?")
        params.append(_iso(since))
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY captured_at, symbol"

    with _connect() as conn:
        return pd.read_sql_query(query, conn, params=params)
