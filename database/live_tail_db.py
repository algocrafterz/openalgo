"""Isolated audit store for the Live Tail page (db/live_tail.db).

Separate sqlite file on purpose: it is NOT signal_engine trades.db / risk.db / breakingtrade.db and
holds no paper book. One row per live (or dry-run) order attempt: the entry and its protective stop (the
only two orders the page ever places). The unique indexes are the server-side dedupe:

  * idempotency_key is unique: one click (one confirm dialog) can never create two rows.
  * (signal_id, kind) is unique among LIVE rows that are not REFUSED / REJECTED: one live order per
    signal and kind. A broker REJECTED row frees the slot (nothing rests at the broker); an UNKNOWN
    row does not (it may rest), so an ambiguous order is never duplicated.

Connections are opened per call and closed (no pool, no module-level handle).
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import datetime

BUSY_TIMEOUT_S = 5.0

KIND_ENTRY = "ENTRY"
KIND_SL = "SL"

MODE_LIVE = "LIVE"
MODE_DRY = "DRY_RUN"

ST_REFUSED = "REFUSED"
ST_DRY = "DRY_RUN"
ST_SUBMITTING = "SUBMITTING"
ST_ACCEPTED = "ACCEPTED"
ST_REJECTED = "REJECTED"
ST_UNKNOWN = "UNKNOWN"
ST_CANCELLED = (
    "CANCELLED"  # legacy status kept for old rows and the unique-index filter; never written now
)

#: statuses that count towards the per-day live order cap
COUNTED_STATUSES = (ST_SUBMITTING, ST_ACCEPTED, ST_UNKNOWN)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_tail_orders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL,
    signal_id       TEXT NOT NULL,
    kind            TEXT NOT NULL,
    parent_id       INTEGER,
    day             TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    exchange        TEXT NOT NULL DEFAULT 'NSE',
    side            TEXT NOT NULL,
    qty             INTEGER NOT NULL DEFAULT 0,
    price           REAL,
    trigger_price   REAL,
    sl_price        REAL,
    tp1_price       REAL,
    risk_rupees     REAL,
    margin_required REAL,
    mode            TEXT NOT NULL,
    status          TEXT NOT NULL,
    order_id        TEXT,
    broker_status   TEXT,
    refusal_reason  TEXT,
    broker_response TEXT,
    username        TEXT,
    filled_qty      INTEGER,
    fill_price      REAL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_live_tail_key ON live_tail_orders (idempotency_key);
CREATE UNIQUE INDEX IF NOT EXISTS ux_live_tail_signal_kind ON live_tail_orders (signal_id, kind)
    WHERE mode = 'LIVE' AND status NOT IN ('REFUSED', 'REJECTED', 'CANCELLED');
CREATE INDEX IF NOT EXISTS ix_live_tail_day ON live_tail_orders (day, id);
CREATE TABLE IF NOT EXISTS live_tail_day (
    day             TEXT PRIMARY KEY,
    capital_start   REAL NOT NULL,
    recorded_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS live_tail_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT NOT NULL,
    updated_by TEXT
);
CREATE TABLE IF NOT EXISTS live_tail_settings_audit (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    username  TEXT,
    key       TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    note      TEXT
);
CREATE TABLE IF NOT EXISTS live_tail_trades (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_row_id    INTEGER NOT NULL,
    signal_id       TEXT NOT NULL,
    day             TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    side            TEXT NOT NULL,
    tpo             TEXT,
    grade           TEXT,
    grade_score     REAL,
    grade_reasons   TEXT,
    grade_override  INTEGER NOT NULL DEFAULT 0,
    size_mult       REAL,
    mode            TEXT NOT NULL,
    planned_entry   REAL,
    planned_sl      REAL,
    planned_tp1     REAL,
    limit_price     REAL,
    qty             INTEGER,
    qty_full        INTEGER,
    capital         REAL,
    risk_rupees     REAL,
    entry_order_id  TEXT,
    fill_qty        INTEGER,
    fill_price      REAL,
    sl_order_id     TEXT,
    exit_order_id   TEXT,
    exit_qty        INTEGER,
    exit_price      REAL,
    exit_time       TEXT,
    exit_reason     TEXT,
    realised_pnl    REAL,
    realised_r      REAL,
    slippage        REAL,
    slippage_r      REAL,
    status          TEXT NOT NULL,
    opened_at       TEXT NOT NULL,
    closed_at       TEXT,
    last_reconciled TEXT,
    updated_at      TEXT NOT NULL,
    param_hash      TEXT,
    grade_snapshot_id   INTEGER,
    grade_snapshot_hash TEXT,
    grade_config_version TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_live_tail_trade_entry ON live_tail_trades (entry_row_id);
CREATE INDEX IF NOT EXISTS ix_live_tail_trade_day ON live_tail_trades (day);
CREATE TABLE IF NOT EXISTS strategy_param_snapshots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    day         TEXT NOT NULL,
    taken_at    TEXT NOT NULL,
    hash        TEXT NOT NULL,
    params_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_param_snap_day ON strategy_param_snapshots (day, id);
CREATE TABLE IF NOT EXISTS signal_grade_snapshots (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_key           TEXT NOT NULL,
    day                  TEXT NOT NULL,
    symbol               TEXT NOT NULL,
    side                 TEXT NOT NULL,
    engine_sig_id        TEXT,
    emitted_at           TEXT,
    computed_at          TEXT NOT NULL,
    after_the_fact       INTEGER NOT NULL DEFAULT 0,
    grade                TEXT NOT NULL,
    score                REAL NOT NULL,
    size_multiplier_base REAL NOT NULL,
    c_override_mult      REAL NOT NULL,
    engine_declined      INTEGER NOT NULL DEFAULT 0,
    reasons_json         TEXT NOT NULL,
    inputs_json          TEXT NOT NULL,
    config_version       TEXT NOT NULL,
    config_json          TEXT NOT NULL,
    snapshot_hash        TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_grade_snapshot_key ON signal_grade_snapshots (signal_key);
CREATE INDEX IF NOT EXISTS ix_grade_snapshot_day ON signal_grade_snapshots (day);
CREATE TRIGGER IF NOT EXISTS trg_grade_snapshot_no_update BEFORE UPDATE ON signal_grade_snapshots
BEGIN SELECT RAISE(ABORT, 'grade snapshots are immutable'); END;
CREATE TRIGGER IF NOT EXISTS trg_grade_snapshot_no_delete BEFORE DELETE ON signal_grade_snapshots
BEGIN SELECT RAISE(ABORT, 'grade snapshots are immutable'); END;
CREATE TABLE IF NOT EXISTS live_tail_day_snapshots (
    day        TEXT NOT NULL,
    minute     TEXT NOT NULL,
    capital    REAL,
    realised   REAL,
    open_pnl   REAL,
    total      REAL,
    PRIMARY KEY (day, minute)
);
"""

_COLUMNS = (
    "idempotency_key",
    "signal_id",
    "kind",
    "parent_id",
    "day",
    "symbol",
    "exchange",
    "side",
    "qty",
    "price",
    "trigger_price",
    "sl_price",
    "tp1_price",
    "risk_rupees",
    "margin_required",
    "mode",
    "status",
    "order_id",
    "broker_status",
    "refusal_reason",
    "broker_response",
    "username",
    "filled_qty",
    "fill_price",
)


class DuplicateKey(Exception):
    """The idempotency key already has a row."""


class DuplicateSignal(Exception):
    """The signal already has a live order of this kind."""


class DailyLimit(Exception):
    """The per-day live order cap is reached."""


def db_path() -> str:
    """Resolved at call time so tests can redirect it with LIVE_TAIL_DB_PATH."""
    env = os.getenv("LIVE_TAIL_DB_PATH")
    if env:
        return env
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "db", "live_tail.db")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _connect() -> sqlite3.Connection:
    path = db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_S, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(BUSY_TIMEOUT_S * 1000)}")
    conn.executescript(_SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring a prototype-era db up to date: two new columns and the wider unique-index filter."""
    tcols = {r[1] for r in conn.execute("PRAGMA table_info(live_tail_trades)")}
    if "param_hash" not in tcols:
        conn.execute("ALTER TABLE live_tail_trades ADD COLUMN param_hash TEXT")
    for name, decl in (
        ("grade_snapshot_id", "INTEGER"),
        ("grade_snapshot_hash", "TEXT"),
        ("grade_config_version", "TEXT"),
    ):
        if name not in tcols:
            conn.execute(f"ALTER TABLE live_tail_trades ADD COLUMN {name} {decl}")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(live_tail_orders)")}
    for name, decl in (("filled_qty", "INTEGER"), ("fill_price", "REAL")):
        if name not in cols:
            conn.execute(f"ALTER TABLE live_tail_orders ADD COLUMN {name} {decl}")
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'ux_live_tail_signal_kind'"
    ).fetchone()
    if row and "CANCELLED" not in (row[0] or ""):
        conn.execute("DROP INDEX ux_live_tail_signal_kind")
        conn.execute(
            "CREATE UNIQUE INDEX ux_live_tail_signal_kind ON live_tail_orders (signal_id, kind) "
            "WHERE mode = 'LIVE' AND status NOT IN ('REFUSED', 'REJECTED', 'CANCELLED')"
        )


def insert_row(fields: dict, max_live_per_day: int | None = None) -> int:
    """Insert one audit row. Raises DuplicateKey / DuplicateSignal / DailyLimit.

    The day cap is counted inside the same write transaction as the insert, so two clicks
    cannot both pass it.
    """
    row = {c: fields.get(c) for c in _COLUMNS}
    row["qty"] = int(row["qty"] or 0)
    row["exchange"] = row["exchange"] or "NSE"
    now = _now()
    cols = ", ".join((*_COLUMNS, "created_at", "updated_at"))
    marks = ", ".join("?" * (len(_COLUMNS) + 2))
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if (
                max_live_per_day is not None
                and row["mode"] == MODE_LIVE
                and row["kind"] == KIND_ENTRY
                and row["status"] in COUNTED_STATUSES
            ):
                marks_st = ",".join("?" * len(COUNTED_STATUSES))
                n = conn.execute(
                    "SELECT COUNT(*) FROM live_tail_orders WHERE day = ? AND mode = 'LIVE' "
                    f"AND kind = 'ENTRY' AND status IN ({marks_st})",
                    (row["day"], *COUNTED_STATUSES),
                ).fetchone()[0]
                if n >= max_live_per_day:
                    raise DailyLimit(f"{n} live orders already today (cap {max_live_per_day})")
            cur = conn.execute(
                f"INSERT INTO live_tail_orders ({cols}) VALUES ({marks})",
                (*(row[c] for c in _COLUMNS), now, now),
            )
            new_id = int(cur.lastrowid or 0)
            conn.execute("COMMIT")
            return new_id
        except sqlite3.IntegrityError as exc:
            conn.execute("ROLLBACK")
            text = str(exc)
            if "idempotency_key" in text:
                raise DuplicateKey(text) from exc
            raise DuplicateSignal(text) from exc
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def update_row(row_id: int, **fields) -> None:
    allowed = {c for c in _COLUMNS if c not in ("idempotency_key", "signal_id", "kind")}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"cannot update {sorted(bad)}")
    if not fields:
        return
    sets = ", ".join(f"{k} = ?" for k in fields)
    with closing(_connect()) as conn:
        conn.execute(
            f"UPDATE live_tail_orders SET {sets}, updated_at = ? WHERE id = ?",
            (*fields.values(), _now(), row_id),
        )


def get_row(row_id: int) -> dict | None:
    with closing(_connect()) as conn:
        r = conn.execute("SELECT * FROM live_tail_orders WHERE id = ?", (row_id,)).fetchone()
        return dict(r) if r else None


def get_by_key(key: str) -> dict | None:
    with closing(_connect()) as conn:
        r = conn.execute(
            "SELECT * FROM live_tail_orders WHERE idempotency_key = ?", (key,)
        ).fetchone()
        return dict(r) if r else None


def list_day(day: str) -> list[dict]:
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM live_tail_orders WHERE day = ? ORDER BY id DESC", (day,)
        ).fetchall()
        return [dict(r) for r in rows]


def live_for_signal(signal_id: str) -> list[dict]:
    """LIVE rows of a signal that still hold its slot (not REFUSED / REJECTED)."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM live_tail_orders WHERE signal_id = ? AND mode = 'LIVE' "
            "AND status NOT IN ('REFUSED', 'REJECTED', 'CANCELLED') ORDER BY id",
            (signal_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def count_live_entries(day: str) -> int:
    marks = ",".join("?" * len(COUNTED_STATUSES))
    with closing(_connect()) as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM live_tail_orders WHERE day = ? AND mode = 'LIVE' "
                f"AND kind = 'ENTRY' AND status IN ({marks})",
                (day, *COUNTED_STATUSES),
            ).fetchone()[0]
        )


def live_order_rows(day: str) -> list[dict]:
    """LIVE rows of the day that hold a broker order id (entry, SL, exit), oldest first."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM live_tail_orders WHERE day = ? AND mode = 'LIVE' "
            "AND order_id IS NOT NULL ORDER BY id",
            (day,),
        ).fetchall()
        return [dict(r) for r in rows]


def record_day_capital(day: str, capital: float) -> float:
    """Remember the first real capital seen today (basis of the default day loss limit)."""
    with closing(_connect()) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO live_tail_day (day, capital_start, recorded_at) VALUES (?, ?, ?)",
            (day, float(capital), _now()),
        )
        return float(
            conn.execute(
                "SELECT capital_start FROM live_tail_day WHERE day = ?", (day,)
            ).fetchone()[0]
        )


# ---------------------------------------------------------------- settings + audit


def get_settings() -> dict[str, str | None]:
    with closing(_connect()) as conn:
        return {
            r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM live_tail_settings")
        }


def set_setting(
    key: str,
    value: str | None,
    username: str | None = None,
    note: str | None = None,
    ts: str | None = None,
) -> None:
    """Upsert one setting and append an audit row (old -> new) in the same transaction."""
    stamp = ts or _now()
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            old = conn.execute(
                "SELECT value FROM live_tail_settings WHERE key = ?", (key,)
            ).fetchone()
            conn.execute(
                "INSERT INTO live_tail_settings (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at, "
                "updated_by = excluded.updated_by",
                (key, value, stamp, username),
            )
            conn.execute(
                "INSERT INTO live_tail_settings_audit (ts, username, key, old_value, new_value, note) VALUES (?, ?, ?, ?, ?, ?)",
                (stamp, username, key, old["value"] if old else None, value, note),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def delete_setting(key: str, username: str | None = None, ts: str | None = None) -> None:
    """Remove a stored value so the env / built-in default applies again (audited)."""
    stamp = ts or _now()
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            old = conn.execute(
                "SELECT value FROM live_tail_settings WHERE key = ?", (key,)
            ).fetchone()
            if old is not None:
                conn.execute("DELETE FROM live_tail_settings WHERE key = ?", (key,))
                conn.execute(
                    "INSERT INTO live_tail_settings_audit (ts, username, key, old_value, new_value, note) VALUES (?, ?, ?, ?, NULL, 'reset to default')",
                    (stamp, username, key, old["value"]),
                )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def list_settings_audit(limit: int = 50) -> list[dict]:
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM live_tail_settings_audit ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------- trade log

_TRADE_COLUMNS = (
    "entry_row_id",
    "signal_id",
    "day",
    "symbol",
    "side",
    "tpo",
    "grade",
    "grade_score",
    "grade_reasons",
    "grade_override",
    "size_mult",
    "mode",
    "planned_entry",
    "planned_sl",
    "planned_tp1",
    "limit_price",
    "qty",
    "qty_full",
    "capital",
    "risk_rupees",
    "entry_order_id",
    "fill_qty",
    "fill_price",
    "sl_order_id",
    "exit_order_id",
    "exit_qty",
    "exit_price",
    "exit_time",
    "exit_reason",
    "realised_pnl",
    "realised_r",
    "slippage",
    "slippage_r",
    "status",
    "closed_at",
    "last_reconciled",
    "param_hash",
    "grade_snapshot_id",
    "grade_snapshot_hash",
    "grade_config_version",
)
TRADE_OPEN, TRADE_CLOSED, TRADE_NOFILL, TRADE_DRY = "OPEN", "CLOSED", "NOFILL", "DRY"


def upsert_trade(entry_row_id: int, **fields) -> int:
    """Insert (first time) or update the one trade-log row of an entry row. Idempotent."""
    bad = set(fields) - set(_TRADE_COLUMNS)
    if bad:
        raise ValueError(f"unknown trade columns {sorted(bad)}")
    now = _now()
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "SELECT id FROM live_tail_trades WHERE entry_row_id = ?", (entry_row_id,)
            ).fetchone()
            if cur is None:
                row = {c: fields.get(c) for c in _TRADE_COLUMNS}
                row["entry_row_id"] = entry_row_id
                row["grade_override"] = int(row["grade_override"] or 0)
                row["status"] = row["status"] or TRADE_OPEN
                cols = ", ".join((*_TRADE_COLUMNS, "opened_at", "updated_at"))
                marks = ", ".join("?" * (len(_TRADE_COLUMNS) + 2))
                c = conn.execute(
                    f"INSERT INTO live_tail_trades ({cols}) VALUES ({marks})",
                    (*(row[k] for k in _TRADE_COLUMNS), now, now),
                )
                tid = int(c.lastrowid or 0)
            else:
                tid = int(cur["id"])
                if fields:
                    sets = ", ".join(f"{k} = ?" for k in fields)
                    conn.execute(
                        f"UPDATE live_tail_trades SET {sets}, updated_at = ? WHERE id = ?",
                        (*fields.values(), now, tid),
                    )
            conn.execute("COMMIT")
            return tid
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def get_trade(entry_row_id: int) -> dict | None:
    with closing(_connect()) as conn:
        r = conn.execute(
            "SELECT * FROM live_tail_trades WHERE entry_row_id = ?", (entry_row_id,)
        ).fetchone()
        return dict(r) if r else None


def list_trades(day_from: str, day_to: str, include_dry: bool = False) -> list[dict]:
    sql = "SELECT * FROM live_tail_trades WHERE day >= ? AND day <= ?"
    if not include_dry:
        sql += " AND mode = 'LIVE'"
    sql += " ORDER BY day, COALESCE(exit_time, opened_at), id"
    with closing(_connect()) as conn:
        return [dict(r) for r in conn.execute(sql, (day_from, day_to)).fetchall()]


def open_trades(day: str | None = None) -> list[dict]:
    sql = "SELECT * FROM live_tail_trades WHERE mode = 'LIVE' AND status = 'OPEN'"
    args: tuple = ()
    if day:
        sql += " AND day = ?"
        args = (day,)
    with closing(_connect()) as conn:
        return [dict(r) for r in conn.execute(sql + " ORDER BY id", args).fetchall()]


def save_snapshot(day: str, minute: str, capital, realised, open_pnl, total) -> None:
    """One day-P&L snapshot per (day, minute); a repeat within the minute overwrites (idempotent)."""
    with closing(_connect()) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO live_tail_day_snapshots (day, minute, capital, realised, open_pnl, total) VALUES (?,?,?,?,?,?)",
            (day, minute, capital, realised, open_pnl, total),
        )


def list_snapshots(day_from: str, day_to: str) -> list[dict]:
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM live_tail_day_snapshots WHERE day >= ? AND day <= ? ORDER BY day, minute",
            (day_from, day_to),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------- strategy parameter snapshots


def record_param_snapshot(
    day: str, param_hash: str, params_json: str, taken_at: str | None = None
) -> bool:
    """Append a snapshot for the IST day unless the day's latest one already has this hash.

    Idempotent: the first load of a day inserts, repeats with the same hash do nothing, and a changed
    hash inserts one more row (an intraday version). Returns True when a row was written."""
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            last = conn.execute(
                "SELECT hash FROM strategy_param_snapshots WHERE day = ? ORDER BY id DESC LIMIT 1",
                (day,),
            ).fetchone()
            wrote = last is None or last["hash"] != param_hash
            if wrote:
                conn.execute(
                    "INSERT INTO strategy_param_snapshots (day, taken_at, hash, params_json) VALUES (?, ?, ?, ?)",
                    (day, taken_at or _now(), param_hash, params_json),
                )
            conn.execute("COMMIT")
            return wrote
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def list_param_snapshots(day: str) -> list[dict]:
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT day, taken_at, hash, params_json FROM strategy_param_snapshots WHERE day = ? ORDER BY id",
            (day,),
        ).fetchall()
        return [dict(r) for r in rows]


def last_param_day_before(day: str) -> str | None:
    with closing(_connect()) as conn:
        r = conn.execute(
            "SELECT MAX(day) AS d FROM strategy_param_snapshots WHERE day < ?", (day,)
        ).fetchone()
        return r["d"] if r and r["d"] else None


# ---------------------------------------------------------------- frozen grade snapshots
#
# Insert-once. There is deliberately NO update or delete function, and two triggers abort any UPDATE /
# DELETE, so a stored grade can never change (not by a later poll, a config edit, or a bug).

_SNAP_COLUMNS = (
    "signal_key",
    "day",
    "symbol",
    "side",
    "engine_sig_id",
    "emitted_at",
    "computed_at",
    "after_the_fact",
    "grade",
    "score",
    "size_multiplier_base",
    "c_override_mult",
    "engine_declined",
    "reasons_json",
    "inputs_json",
    "config_version",
    "config_json",
    "snapshot_hash",
)


def insert_grade_snapshot(rec: dict) -> bool:
    """INSERT OR IGNORE one frozen grade. True when THIS call wrote it, False when one already existed."""
    row = {c: rec.get(c) for c in _SNAP_COLUMNS}
    row["after_the_fact"] = int(bool(row["after_the_fact"]))
    row["engine_declined"] = int(bool(row["engine_declined"]))
    marks = ", ".join("?" * len(_SNAP_COLUMNS))
    with closing(_connect()) as conn:
        cur = conn.execute(
            f"INSERT OR IGNORE INTO signal_grade_snapshots ({', '.join(_SNAP_COLUMNS)}) VALUES ({marks})",
            tuple(row[c] for c in _SNAP_COLUMNS),
        )
        return cur.rowcount > 0


def get_grade_snapshot(signal_key: str) -> dict | None:
    with closing(_connect()) as conn:
        r = conn.execute(
            "SELECT * FROM signal_grade_snapshots WHERE signal_key = ?", (signal_key,)
        ).fetchone()
        return dict(r) if r else None


def list_grade_snapshots(day: str) -> dict[str, dict]:
    """signal_key -> snapshot for one day."""
    with closing(_connect()) as conn:
        rows = conn.execute("SELECT * FROM signal_grade_snapshots WHERE day = ?", (day,)).fetchall()
        return {r["signal_key"]: dict(r) for r in rows}
