"""Database outbox: BreakingTrade signals reach the engine without Telegram.

The BreakingTrade poller is a separate process. It used to post each trade signal and each TP exit
into a Telegram channel so the engine's Telethon listener could read it back. Telegram now refuses
the bot post, and a signal that never reaches the engine is a signal that never trades. The poller
now writes the signal into the `outbox` table (named `alerts` before 2026-12) of data/breakingtrade.db (engine_status = 'pending')
and this module, running inside the engine, drains those rows into main.handle_message, the same
entry point the listener uses. No network service is added and no Pine path changes.

ROW LIFECYCLE (outbox.engine_status)

    pending -> claimed -> consumed     handed to the engine pipeline (delivered is set to 1)
                       -> declined     a gate refused it (channel disabled, phase mismatch)
                       -> expired      too old for an entry, or created before the cutover
                       -> failed       an exit that failed BEFORE any order, after the attempt cap
                       -> unconfirmed  an exit or an entry that may have sent an order; needs an
                                       operator (an entry is never redispatched)
                       -> pending      a failed dispatch released for retry

GATES. The drain applies the two gates the Telegram path applied. Gate 1: the channel entry named in
the row (engine_channel, resolved by the poller from the strategy and the OpenAlgo phase at write
time) must exist and be enabled in config.yaml telegram.channels. Gate 2: that channel's phase
suffix must match OpenAlgo's running phase (listener._phase_mismatch). A refusal is recorded and
nothing is dispatched.

FRESHNESS. The row's created_at is the signal origin. It is passed through freshness.origin_scope,
so dispatch_signal refuses an entry older than stale_signal_seconds exactly as it does for a
Telegram message. An EXIT is never refused for age: closing risk must stay possible.

ATOMIC CLAIM. A row is claimed by one UPDATE ... WHERE engine_status = 'pending' and the claim only
counts when exactly one row changed, so two drain workers (or two processes) can never both
dispatch one row. The claim is written BEFORE the dispatch.

CRASH WINDOW (a row found 'claimed' when the engine starts, so a previous run died holding it)
  * Entry: look in the trades ledger for the row's deterministic sig_id. Found: the engine already
    acted, mark consumed. Not found: the order may have been sent and not yet booked (a crash can
    land after the send and before the ledger write), and nothing durable can prove otherwise. The
    entry is NOT released and NOT redispatched. It is 'unconfirmed' with a CRITICAL log, so an
    operator checks the broker position (see the entry rule below).
  * Exit: look in the ledger for a SUCCESS EXIT row for the strategy and symbol written since the
    claim. Found: consumed. Not found: 'unconfirmed' and CRITICAL, full exit or partial. Nothing
    durable can prove the dead run stopped before the order step (a crash can land after the send
    and before any write), so the exit is never repeated blind.

EXIT RETRY RULE. An exit is retried automatically only when the failure is proven to be BEFORE any
order was sent (see "the send boundary" below). A failure at or after the order step, or one where
it cannot be proven that the order step was not reached, ends the row 'unconfirmed' with a CRITICAL log naming the strategy,
symbol, tracked position, sig_id, level, kind, row id and attempts. It is never sent again, not by
the drain, not after a restart, and not by a tp_watch re-queue (tp_watch counts an 'unconfirmed'
level as sent). The one exception is a SUCCESS EXIT row in the ledger: the exit is booked, so the
row is consumed. A partial exit is never retried at all. A pre-send failure is retried until the
attempt cap, then 'failed' and CRITICAL; a tp_watch re-queue of a 'failed' level follows the same
pre-send rule, because 'failed' now only ever means no order was sent. A drain cancelled while an
exit is in flight tries to settle the row by the same rule (unconfirmed unless the pipeline ended
without reaching the order step). The shutdown does not wait for that write; if it is lost, start-up
recovery settles the row at the next start. A ledger that cannot be read leaves a row unjudged: it is looked
at again up to EXIT_MAX_ATTEMPTS times, then an entry is 'failed' and an exit 'unconfirmed'.

UNRESOLVED EXITS. An 'unconfirmed' row stays on the close-day and open-day lists until an
operator checks the broker and runs `PYTHONPATH=. uv run python -m signal_engine.intake.ingest_outbox
--resolve ROW_ID --symbol SYMBOL --note "what was found"`. That sets engine_resolved_at and engine_resolved_note
only. It sends nothing and leaves engine_status 'unconfirmed', so the exit is still never resent.
A square-off at the close is not proof the exit was resolved, so nothing else clears the row.

ENTRY RULE. An entry is dispatched at most once unless its failure is proven to be BEFORE the
send boundary (the order function was never entered, see "the send boundary" below). Such a
pre-send failure is released to pending while the entry is fresh (then expired once stale), and
the sig_id check runs before every dispatch. An entry that raised at or after the send, one whose
send cannot be ruled out, and a claimed entry found at start-up with no ledger row are NOT
redispatched: they end 'unconfirmed' with an "ENTRY UNCONFIRMED" CRITICAL log, and stay on the
close-day and open-day lists until an operator checks the broker position (a BUY may have
filled) and runs --resolve. A restart or crash cannot prove the order was not sent, so it always
takes this route for a claimed entry that is not in the ledger.

CUTOVER. ensure_schema() records a cutover time the first time it runs and expires every
undelivered signal row older than it WITHOUT dispatch (the 67 rows that Telegram never delivered).
A row created before the cutover is also refused by the drain, so it can never be dispatched even
if something sets it back to pending.

CONCURRENCY. The engine process is asyncio. SQLite calls run in a worker thread with a short busy
timeout and a retry loop in Python, so a writer in the poller process can never block the event
loop in C. Every connection is opened and closed inside one call (no leaked file descriptor).
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import functools
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from urllib.request import pathname2url

from loguru import logger

from signal_engine.intake import breakingtrade_tables, freshness
from signal_engine.common.timeutils import IST

#: Set by a test to replace the real engine settings. Left unset in production: _cfg() imports
#: signal_engine.common.config on first use, so the schema functions (and the upgrade migration that
#: imports them) work on a machine where the engine is not configured.
settings = None


def _cfg():
    if settings is not None:
        return settings
    from signal_engine.common.config import settings as real

    return real


DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "breakingtrade.db")

#: Entry kinds the poller writes (alerts._SIGNAL_KINDS) and the TP exit kind (tp_watch).
SIGNAL_KINDS = frozenset(
    {"trade_signal", "trade_signal_watchlist", "trade_signal_ri", "trade_signal_tail"}
)
OUTBOX_KINDS = SIGNAL_KINDS | {"tp_hit"}

PENDING, CLAIMED, CONSUMED = "pending", "claimed", "consumed"
DECLINED, EXPIRED, FAILED, UNCONFIRMED = "declined", "expired", "failed", "unconfirmed"

#: Statuses a TP-hit row can hold while the exit level still counts as sent (tp_watch dedup).
LEVEL_SENT_STATUSES = (PENDING, CLAIMED, CONSUMED, UNCONFIRMED)

#: Columns added to alerts. Order does not matter; names are the contract with the migration.
OUTBOX_COLUMNS = (
    ("engine_status", "TEXT"),
    ("engine_channel", "TEXT"),
    ("engine_dedupe_key", "TEXT"),
    ("engine_sig_id", "TEXT"),
    ("engine_claimed_at", "TEXT"),
    ("engine_consumed_at", "TEXT"),
    ("engine_attempts", "INTEGER DEFAULT 0"),
    ("engine_note", "TEXT"),
    # pid:start-token of the engine run that claimed the row (see RUN_ID and recover()).
    ("engine_owner", "TEXT"),
    # Set only by `--resolve` (an operator closing an 'unconfirmed' exit). Never read by the drain.
    ("engine_resolved_at", "TEXT"),
    ("engine_resolved_note", "TEXT"),
)

_INDEX_SQL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_outbox_engine_dedupe "
    "ON outbox (engine_dedupe_key) WHERE engine_dedupe_key IS NOT NULL "
    "AND engine_status IN ('pending', 'claimed', 'consumed', 'unconfirmed')",
    "CREATE INDEX IF NOT EXISTS idx_outbox_engine_open "
    "ON outbox (engine_status) WHERE engine_status IN ('pending', 'claimed')",
)
_META_SQL = "CREATE TABLE IF NOT EXISTS outbox_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"

POLL_SECONDS = 1.5
#: Startup (prepare + recover) retry backoff: doubles from the poll time up to this many seconds.
STARTUP_RETRY_MAX_SECONDS = 30.0
#: After this many failed startup attempts every failure is also logged at CRITICAL.
STARTUP_CRITICAL_AFTER = 3
# How often the drain looks again when the BreakingTrade database has no signal table yet.
# Kept well under the stale-signal limit so the first entries are not refused as stale.
MISSING_TABLE_RECHECK_SECONDS = 5.0
#: A claim whose owner is still alive is left alone unless it is older than this many seconds.
CLAIM_MAX_AGE_SECONDS = 3600
#: An entry written by an old poller (no engine_status) is only adopted while it is this fresh.
ADOPT_ENTRY_MAX_SECONDS = 60
#: An exit that keeps failing is retried this many times, then marked failed at CRITICAL.
EXIT_MAX_ATTEMPTS = 10
_BUSY_SECONDS = 0.1
_RETRIES = 40
_RETRY_SLEEP = 0.05


def _start_token(pid: int) -> str:
    """A token that identifies one process for its whole life ("" when it is not running).

    On Linux it is the process start tick from /proc, which does not move when the wall clock is
    stepped (WSL does this). Elsewhere it is psutil's create time.
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            tail = fh.read().rsplit(b")", 1)[1].split()
        return "t" + tail[19].decode()  # field 22 of the stat line: starttime in clock ticks
    except FileNotFoundError:
        return "" if os.path.isdir("/proc/self") else _psutil_token(pid)
    except Exception:  # noqa: BLE001 - unreadable: fall through to psutil
        return _psutil_token(pid)


def _psutil_token(pid: int) -> str:
    try:
        import psutil

        return "c" + str(int(psutil.Process(pid).create_time()))
    except Exception:  # noqa: BLE001 - process gone or psutil unusable: no token
        return ""


#: Identity of this engine run, written with every claim: process id plus the process start time,
#: so a reused pid is not mistaken for the run that made the claim.
RUN_ID = f"{os.getpid()}:{_start_token(os.getpid()) or f'u{int(time.time())}'}"


def owner_alive(owner: str | None) -> bool:
    """True when the run named by an owner string is still a live process."""
    if not owner or ":" not in owner:
        return False
    pid_text, _, token = owner.partition(":")
    try:
        pid = int(pid_text)
    except ValueError:
        return False
    current = _start_token(pid)
    if not current:
        return False
    if current[0] == "c" and token[:1] == "c":
        try:
            # psutil derives the start time from the boot time, which can move with the clock.
            return abs(int(current[1:]) - int(token[1:])) <= 5
        except ValueError:
            return False
    return current == token


# -- time and keys ---------------------------------------------------------------------------


def now_ist_text(now: datetime | None = None) -> str:
    """Naive IST text in the same shape outbox.created_at uses."""
    stamp = now.astimezone(IST) if now is not None and now.tzinfo else now
    stamp = stamp or datetime.now(IST)
    return stamp.replace(tzinfo=None, microsecond=0).isoformat(sep=" ")


def origin_of(created_at: str) -> datetime:
    """The signal origin as an aware UTC datetime, from naive IST created_at text."""
    return (
        datetime.fromisoformat(str(created_at).replace("T", " "))
        .replace(tzinfo=IST)
        .astimezone(UTC)
    )


def dedupe_key(kind: str, strategy, symbol, direction, scan, created_at: str) -> str:
    """Stable key for one logical signal: same kind, strategy, symbol, side and scan in one minute."""
    minute = str(created_at)[:16]
    parts = (kind, strategy or "", symbol or "", direction or "", scan or "", minute)
    return "|".join(parts)


def sig_id_for(key: str) -> str:
    """Deterministic engine sig_id derived from the dedupe key (the engine's idempotency key)."""
    return "BTO" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]


# -- schema ----------------------------------------------------------------------------------


# Joins the reason and the tracked position in engine_note; ops/exits.py splits on it.
TRACKED_MARKER = " | tracked_position="


#: The signal table. Named `alerts` until the 2026-12 rename (see breakingtrade_tables.py).
SIGNAL_TABLE = "outbox"


def _read_table(conn: sqlite3.Connection) -> str:
    """The table a read should use: `outbox`, or the legacy `alerts` on a file not yet renamed.

    Only read-only connections can still see the legacy name (a write connection renames it in
    _open), and the unconfirmed-order check must not report "none" just because the rename has
    not run yet.
    """
    have = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN (?, 'alerts')",
            (SIGNAL_TABLE,),
        )
    }
    return "alerts" if "alerts" in have and SIGNAL_TABLE not in have else SIGNAL_TABLE


def _columns(conn: sqlite3.Connection) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({_read_table(conn)})")}


def add_missing_columns(conn: sqlite3.Connection) -> list[str]:
    """Add the outbox columns that are absent. Safe to call from two processes at once."""
    added = []
    existing = _columns(conn)
    for name, coltype in OUTBOX_COLUMNS:
        if name in existing:
            continue
        try:
            conn.execute(f"ALTER TABLE outbox ADD COLUMN {name} {coltype}")
            added.append(name)
        except sqlite3.OperationalError:
            # The other process won the race and added it between our read and our ALTER.
            if name not in _columns(conn):
                raise
    return added


def expire_historical(conn: sqlite3.Connection) -> int:
    """Mark every undelivered signal row created before the cutover 'expired', no dispatch.

    Only rows with no engine_status (written before the outbox existed) and delivered = 0 are
    touched, so a row Telegram delivered, or one the outbox already owns, is left alone.
    """
    cutover = get_cutover(conn)
    if cutover is None:
        return 0
    marks = ",".join("?" for _ in OUTBOX_KINDS)
    cur = conn.execute(
        "UPDATE outbox SET engine_status = ?, engine_consumed_at = ?, "
        "engine_note = 'before outbox cutover, never dispatched' "
        f"WHERE engine_status IS NULL AND delivered = 0 AND kind IN ({marks}) "
        "AND datetime(created_at) < datetime(?)",
        (EXPIRED, now_ist_text(), *sorted(OUTBOX_KINDS), cutover),
    )
    return cur.rowcount


def get_cutover(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT value FROM outbox_meta WHERE key = 'cutover_at'").fetchone()
    return row[0] if row else None


def _is_current(conn: sqlite3.Connection) -> bool:
    """True when the schema is complete, read-only, so a connection that has nothing to do
    never takes the write lock the poller and the drain share."""
    if any(name not in _columns(conn) for name, _ in OUTBOX_COLUMNS):
        return False
    have = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE name IN "
            "('outbox_meta', 'idx_outbox_engine_dedupe', 'idx_outbox_engine_open')"
        )
    }
    return len(have) == 3 and get_cutover(conn) is not None


def ensure_schema(conn: sqlite3.Connection, now: datetime | None = None) -> dict:
    """Idempotently add columns, indexes, the cutover marker, and expire historical rows.

    The first call on a database sets the cutover and expires the rows older than it; every
    later call changes nothing.
    """
    if _is_current(conn):
        return {"added": [], "cutover_set": False, "expired": 0}
    added = add_missing_columns(conn)
    conn.execute(_META_SQL)
    for sql in _INDEX_SQL:
        conn.execute(sql)
    first = (
        conn.execute(
            "INSERT OR IGNORE INTO outbox_meta (key, value) VALUES ('cutover_at', ?)",
            (now_ist_text(now),),
        ).rowcount
        == 1
    )
    expired = expire_historical(conn) if first else 0
    conn.commit()
    return {"added": added, "cutover_set": first, "expired": expired}


def schema_status(conn: sqlite3.Connection) -> dict:
    """What ensure_schema would change, without changing anything."""
    existing = _columns(conn)
    missing = [n for n, _ in OUTBOX_COLUMNS if n not in existing]
    meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'outbox_meta'"
    ).fetchone()
    cutover = get_cutover(conn) if meta else None
    marks = ",".join("?" for _ in OUTBOX_KINDS)
    if "engine_status" in existing:
        undelivered = conn.execute(
            "SELECT COUNT(*) FROM outbox WHERE engine_status IS NULL AND delivered = 0 "
            f"AND kind IN ({marks})",
            tuple(sorted(OUTBOX_KINDS)),
        ).fetchone()[0]
    else:
        undelivered = conn.execute(
            f"SELECT COUNT(*) FROM outbox WHERE delivered = 0 AND kind IN ({marks})",
            tuple(sorted(OUTBOX_KINDS)),
        ).fetchone()[0]
    return {"missing_columns": missing, "cutover_at": cutover, "rows_to_expire": undelivered}


# -- store (all short, each opens and closes its own connection) -------------------------------


def _open(path: str | None = None, read_only: bool = False) -> sqlite3.Connection:
    target = path or DB_PATH
    if read_only:
        conn = sqlite3.connect(
            f"file:{pathname2url(target)}?mode=ro", uri=True, timeout=_BUSY_SECONDS
        )
    else:
        conn = sqlite3.connect(target, timeout=_BUSY_SECONDS)
        try:
            # Rename snapshots/alerts before anything reads or writes the new names. One read of
            # sqlite_master when there is nothing to do.
            breakingtrade_tables.migrate(conn)
        except BaseException:
            conn.close()
            raise
    conn.row_factory = sqlite3.Row
    return conn


def _retrying(fn: Callable, path: str | None, read_only: bool = False):
    """Run fn(conn) with a short busy wait, retrying from Python (never one long C-served wait)."""
    last: Exception | None = None
    for _ in range(_RETRIES):
        try:
            with closing(_open(path, read_only)) as conn:
                result = fn(conn)
                if not read_only:
                    conn.commit()
                return result
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc):
                raise
            last = exc
            time.sleep(_RETRY_SLEEP)
    raise last  # type: ignore[misc]


def signal_table_missing(path: str | None = None) -> str | None:
    """Why the signal table cannot be used yet, or None when it exists. Never creates a file."""
    target = path or DB_PATH
    if not os.path.exists(target):
        return "the database file does not exist"
    # The legacy name counts as present: prepare() opens a write connection, which renames it.
    found = _retrying(
        lambda conn: conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name IN (?, ?)",
            (SIGNAL_TABLE, "alerts"),
        ).fetchone(),
        target,
        read_only=True,
    )
    return None if found else f"the {SIGNAL_TABLE} table does not exist"


def prepare(path: str | None = None) -> dict:
    """Make sure the outbox schema exists. Called once when the drain starts."""
    return _retrying(ensure_schema, path)


def fetch_pending(path: str | None = None, limit: int = 20) -> list[dict]:
    def work(conn):
        rows = conn.execute(
            "SELECT rowid AS id, created_at, kind, symbol, strategy, message, engine_channel, "
            "engine_sig_id, engine_attempts, engine_claimed_at FROM outbox "
            "WHERE engine_status = 'pending' ORDER BY created_at, rowid LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    return _retrying(work, path)


def fetch_claimed(path: str | None = None) -> list[dict]:
    def work(conn):
        rows = conn.execute(
            "SELECT rowid AS id, created_at, kind, symbol, strategy, message, engine_channel, "
            "engine_sig_id, engine_attempts, engine_claimed_at, engine_owner FROM outbox "
            "WHERE engine_status = 'claimed' ORDER BY created_at, rowid"
        ).fetchall()
        return [dict(r) for r in rows]

    return _retrying(work, path)


def claim(
    row_id: int,
    now: datetime | None = None,
    path: str | None = None,
    owner: str | None = None,
) -> bool:
    """Atomically take a pending row. True only for the one caller whose UPDATE changed the row.

    The check (engine_status = 'pending') and the write are one statement, so there is no gap
    between "is it free" and "take it" for a second worker to slip into.
    """

    def work(conn):
        cur = conn.execute(
            "UPDATE outbox SET engine_status = 'claimed', "
            "engine_claimed_at = COALESCE(engine_claimed_at, ?), "
            "engine_attempts = COALESCE(engine_attempts, 0) + 1, engine_owner = ? "
            "WHERE rowid = ? AND engine_status = 'pending'",
            (now_ist_text(now), owner or RUN_ID, row_id),
        )
        return cur.rowcount == 1

    return _retrying(work, path)


def finish(
    row_id: int, status: str, note: str = "", now: datetime | None = None, path: str | None = None
) -> bool:
    """Close a claimed row with its final status. consumed also sets delivered = 1."""

    def work(conn):
        cur = conn.execute(
            "UPDATE outbox SET engine_status = ?, engine_consumed_at = ?, engine_note = ?, "
            "delivered = CASE WHEN ? = 'consumed' THEN 1 ELSE delivered END "
            "WHERE rowid = ? AND engine_status = 'claimed'",
            (status, now_ist_text(now), note[:300], status, row_id),
        )
        return cur.rowcount == 1

    return _retrying(work, path)


def release(row_id: int, note: str = "", path: str | None = None) -> bool:
    """Put a claimed row back to pending (a failed dispatch, or a recovered claim)."""

    def work(conn):
        cur = conn.execute(
            "UPDATE outbox SET engine_status = 'pending', engine_note = ? "
            "WHERE rowid = ? AND engine_status = 'claimed'",
            (note[:300], row_id),
        )
        return cur.rowcount == 1

    return _retrying(work, path)


def fetch_unconfirmed(path: str | None = None) -> list[dict] | None:
    """Every unresolved 'unconfirmed' row (entry or exit). Read-only; None = no database.

    Unresolved means engine_status = 'unconfirmed' and engine_resolved_at is empty, whatever the
    age of the row: only `--resolve` ends it. Nothing else can, not even the close of the day,
    because a square-off does not prove why the position went flat.
    """
    target = path or DB_PATH
    if not os.path.exists(target):
        return None

    def work(conn):
        have = _columns(conn)
        if "engine_status" not in have:
            return []
        resolved = "engine_resolved_at" in have
        rows = conn.execute(
            "SELECT rowid AS id, created_at, kind, symbol, strategy, message, engine_sig_id, "
            "engine_attempts, engine_claimed_at, engine_consumed_at, engine_note "
            f"FROM {_read_table(conn)} WHERE engine_status = 'unconfirmed'"
            + (" AND engine_resolved_at IS NULL" if resolved else "")
            + " ORDER BY created_at, rowid"
        ).fetchall()
        return [dict(r) for r in rows]

    return _retrying(work, target, read_only=True)


def resolve_unconfirmed(
    row_id: int,
    note: str,
    now: datetime | None = None,
    path: str | None = None,
    symbol: str | None = None,
    confirm_no_symbol: bool = False,
) -> bool:
    """Record that an operator checked an 'unconfirmed' order (entry or exit). Sends nothing.

    engine_status stays 'unconfirmed', so tp_watch still counts the level as sent and the order
    can never be queued again. Only the resolved marker is written. False when the row is not an
    unresolved unconfirmed order, or when the outbox has not been migrated (this function never
    changes a schema). When symbol is given it is checked in the same statement as the update
    (case and spaces ignored), so a row that changed state after it was read cannot be resolved
    under the wrong symbol. A row with no recorded symbol has nothing to compare: it is resolved
    only when the operator names the symbol they checked AND sets confirm_no_symbol.
    """

    target = path or DB_PATH
    if not os.path.exists(target):
        logger.warning("Nothing was resolved: the outbox database file does not exist.")
        return False

    def work(conn):
        have = _columns(conn)
        if not {"engine_status", "engine_resolved_at", "engine_resolved_note"} <= have:
            logger.warning(
                "Nothing was resolved: the outbox database has not been migrated yet. "
                "Run the upgrade first."
            )
            return False
        sql = (
            "UPDATE outbox SET engine_resolved_at = ?, engine_resolved_note = ? "
            "WHERE rowid = ? AND engine_status = 'unconfirmed' AND engine_resolved_at IS NULL"
        )
        args: tuple = (now_ist_text(now), note[:300], row_id)
        if symbol is not None and symbol.strip():
            sql += (
                " AND (lower(trim(symbol)) = lower(trim(?))"
                " OR (trim(coalesce(symbol, '')) = '' AND ?))"
            )
            args += (symbol, 1 if confirm_no_symbol else 0)
        else:
            sql += " AND trim(coalesce(symbol, '')) <> ''"
        cur = conn.execute(sql, args)
        return cur.rowcount == 1

    return _retrying(work, path)


def _route_kind(kind: str, strategy: str | None) -> str:
    """The signal kind whose channel a row belongs to. A tp_hit follows its strategy's entry."""
    if kind != "tp_hit":
        return kind
    name = (strategy or "").upper()
    if name.endswith("WATCHLIST"):
        return "trade_signal_watchlist"
    if name.endswith("-RI"):
        return "trade_signal_ri"
    if name.endswith("-TAIL"):
        return "trade_signal_tail"
    return "trade_signal"


def adopt_unowned(now: datetime | None = None, path: str | None = None) -> dict:
    """Settle signal rows an OLD poller wrote after the cutover (engine_status stays NULL).

    Such a poller still posts to Telegram and records delivered = 0 when Telegram refuses, so
    nothing would ever dispatch or expire the row. Decision, made so that adopting is safe:
      * an EXIT (tp_hit) is adopted as pending whatever its age: closing risk must stay possible,
        and a repeat of a full exit is a no-op (a partial one is guarded by the retry check);
      * an ENTRY is adopted only while it is fresher than ADOPT_ENTRY_MAX_SECONDS. An older entry
        is marked expired with a WARNING, because trading a stale entry is the harm the outbox
        exists to prevent.
    Rows with delivered = 1 are Telegram-delivered and are never touched.
    """
    from signal_engine.analysis.breakingtrade import alerts

    stamp = now or datetime.now(UTC)
    counts = {"adopted": 0, "expired": 0, "failed": 0}
    marks = ",".join("?" for _ in OUTBOX_KINDS)

    def candidates(conn):
        cutover = get_cutover(conn)
        if cutover is None:
            return []
        return conn.execute(
            "SELECT rowid AS id, created_at, kind, symbol, strategy, direction, scan FROM outbox "
            f"WHERE engine_status IS NULL AND delivered = 0 AND kind IN ({marks}) "
            "AND datetime(created_at) >= datetime(?)",
            (*sorted(OUTBOX_KINDS), cutover),
        ).fetchall()

    # The phase lookup may call OpenAlgo over the network. It runs here, with no database
    # transaction open, so a slow lookup can never hold the SQLite write lock. The drain still
    # applies the live phase gate at dispatch (_phase_refusal), so a channel name resolved a
    # moment before the write is only a label and never the final decision.
    routes = {_route_kind(r["kind"], r["strategy"]) for r in _retrying(candidates, path)}
    channels = {route: alerts.channel_name_for(route) for route in sorted(routes)}

    def work(conn):
        counts.update(adopted=0, expired=0, failed=0)
        rows = candidates(conn)
        for row in rows:
            try:
                age = (stamp - origin_of(row["created_at"])).total_seconds()
            except Exception:
                _fail_unreadable_row(conn, row, stamp)
                counts["failed"] += 1
                continue
            if row["kind"] != "tp_hit" and age > ADOPT_ENTRY_MAX_SECONDS:
                conn.execute(
                    "UPDATE outbox SET engine_status = ?, engine_consumed_at = ?, engine_note = ? "
                    "WHERE rowid = ? AND engine_status IS NULL",
                    (EXPIRED, now_ist_text(stamp), f"old poller entry, {age:.0f}s old", row["id"]),
                )
                logger.warning(
                    f"Outbox row {row['id']} ({row['kind']} {row['symbol']}) was written by an "
                    f"old poller {age:.0f}s ago; too old to trade, marked expired"
                )
                counts["expired"] += 1
                continue
            route = _route_kind(row["kind"], row["strategy"])
            if route not in channels:
                continue  # a kind that appeared after the lookup: adopted on the next pass
            key = dedupe_key(
                row["kind"],
                row["strategy"],
                row["symbol"],
                row["direction"],
                row["scan"],
                row["created_at"],
            )
            sig = sig_id_for(key) if row["kind"] in SIGNAL_KINDS else None
            try:
                conn.execute(
                    "UPDATE outbox SET engine_status = 'pending', engine_channel = ?, "
                    "engine_dedupe_key = ?, engine_sig_id = ?, engine_note = 'adopted from old poller' "
                    "WHERE rowid = ? AND engine_status IS NULL",
                    (channels[route], key, sig, row["id"]),
                )
                counts["adopted"] += 1
            except sqlite3.IntegrityError:
                conn.execute(
                    "UPDATE outbox SET engine_status = ?, engine_consumed_at = ?, engine_note = ? "
                    "WHERE rowid = ? AND engine_status IS NULL",
                    (EXPIRED, now_ist_text(stamp), "duplicate of a queued signal", row["id"]),
                )
                counts["expired"] += 1
        return rows

    rows = _retrying(work, path)
    if rows:
        logger.warning(f"Outbox found {len(rows)} row(s) from an old poller: {counts}")
    return counts


def _fail_unreadable_row(conn: sqlite3.Connection, row, stamp: datetime | None = None) -> None:
    """Mark an unadopted row 'failed' because its timestamp cannot be read. Never silent."""
    logger.exception(
        f"Outbox row {row['id']} has an unreadable created_at {row['created_at']!r}; marked "
        f"failed (strategy={row['strategy']} symbol={row['symbol']} kind={row['kind']})"
    )
    if row["kind"] == "tp_hit":
        logger.critical(
            f"EXIT NOT DISPATCHED: {row['strategy']} {row['symbol']} (outbox row {row['id']}) "
            "has an unreadable time stamp. The position may still be open."
        )
    conn.execute(
        "UPDATE outbox SET engine_status = ?, engine_consumed_at = ?, engine_note = ? "
        "WHERE rowid = ? AND engine_status IS NULL",
        (FAILED, now_ist_text(stamp), "unreadable created_at, never dispatched", row["id"]),
    )


def cutover_of(path: str | None = None) -> str | None:
    def work(conn):
        return get_cutover(conn)

    return _retrying(work, path)


# -- engine-side ledger evidence (runs on the event loop thread, like every other db call) ------


_LEVEL_RE = re.compile(r"tplevel\s*:\s*([^\s|]+)", re.IGNORECASE)


def _tp_level(text: str | None) -> str | None:
    match = _LEVEL_RE.search(text or "")
    return match.group(1).upper() if match else None


def _exit_written_since(strategy: str, symbol: str, since: str, message: str | None = None) -> bool:
    """True when the ledger holds a SUCCESSFUL EXIT for this exit written since the claim.

    A DECLINED, ERROR or TIMEOUT row sold nothing and does not count. When the row's message
    names a TP level, only an EXIT of that same level counts: the ledger stores the exit alert's
    text, so another level's exit (a different slice) does not prove this one ran. A partial exit
    whose outcome is unknown is still never repeated: recover() sends it to 'unconfirmed'.
    """
    from signal_engine.engine import db

    rows = (
        db._get_connection()
        .execute(
            "SELECT raw_message, context FROM trades WHERE upper(strategy) = ? "
            "AND upper(symbol) = ? AND direction = 'EXIT' AND status = 'SUCCESS' "
            "AND datetime(executed_at) >= datetime(?)",
            ((strategy or "").upper(), (symbol or "").upper(), since),
        )
        .fetchall()
    )
    level = _tp_level(message)
    if level is None:
        return bool(rows)
    return any(level in _ledger_levels(r[0], r[1]) for r in rows)


def _ledger_levels(raw_message: str | None, context: str | None) -> set[str]:
    """TP levels an EXIT ledger row names: from the alert text, or the tracker's exit_types."""
    levels = set()
    found = _tp_level(raw_message)
    if found:
        levels.add(found)
    try:
        types = json.loads(context or "{}").get("exit_types") or []
    except (ValueError, AttributeError):
        types = []
    levels.update(str(t).upper() for t in types)
    return levels


def _describe(text: str):
    """(is_exit, full_exit, strategy) of a signal message, or (False, False, None) if unreadable."""
    from signal_engine.engine.models import Direction
    from signal_engine.intake.normalizer import normalize
    from signal_engine.intake.parser import parse

    try:
        signal = parse(normalize(text))
    except Exception:  # noqa: BLE001 - an unreadable message is simply not an exit
        return False, False, None
    if signal is None:
        return False, False, None
    is_exit = signal.direction == Direction.EXIT
    pct = signal.exit_qty_pct
    return is_exit, is_exit and (pct is None or pct >= 1.0), signal.strategy


def _entry_side(text: str) -> str:
    """BUY or SELL for an entry message (LONG buys, SHORT sells); '-' when unreadable."""
    from signal_engine.engine.models import Direction
    from signal_engine.intake.normalizer import normalize
    from signal_engine.intake.parser import parse

    try:
        signal = parse(normalize(text))
    except Exception:  # noqa: BLE001 - an unreadable message has no side to name
        return "-"
    if signal is None:
        return "-"
    return {Direction.LONG: "BUY", Direction.SHORT: "SELL"}.get(signal.direction, "-")


def dispatch_text(row: dict, is_exit: bool) -> str:
    """The text handed to handle_message. An entry carries its deterministic SigID."""
    text = row["message"]
    sig = row.get("engine_sig_id")
    if not is_exit and sig and "sigid:" not in text.lower():
        text = f"{text}\nSigID: {sig}"
    return text


# -- the send boundary ------------------------------------------------------------------------
#
# An exit may be retried only when the failure is PROVEN to be before any order was sent. The
# proof is a per-dispatch probe. _dispatch puts a fresh dict in _SEND_PROBE before it calls
# handle_message. The pipeline runs as a task created after that, so it inherits the same dict
# through its context. main.send_order and executor.send_order are wrapped once (idempotent); the
# wrapper sets probe["entered"] = True the instant the order function is entered, BEFORE the call,
# so the flag is still there when the call, or anything after it, raises. No change to main.py.
# The drain runs on the engine's asyncio loop only (no thread touches the probe).

_SEND_PROBE: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "outbox_send_probe", default=None
)


def _wrap_send_order(module) -> None:
    current = getattr(module, "send_order", None)
    if current is None or getattr(current, "_outbox_probe", None) is True:
        return  # a mock reports any attribute, hence "is True"

    @functools.wraps(current)
    async def probing_send_order(*args, **kwargs):
        probe = _SEND_PROBE.get()
        if probe is not None:
            probe["entered"] = True
        return await current(*args, **kwargs)

    probing_send_order._outbox_probe = True
    probing_send_order._outbox_original = current
    module.send_order = probing_send_order


def install_send_probe() -> None:
    """Wrap every place the engine reaches send_order by name. Safe to call any number of times."""
    from signal_engine.engine import executor, main

    _wrap_send_order(main)
    _wrap_send_order(executor)


# -- the drain -------------------------------------------------------------------------------


class OutboxDrain:
    """Polls pending outbox rows and dispatches each through handle_message once."""

    def __init__(
        self,
        handle_message: Callable,
        *,
        db_path: str | None = None,
        clock: Callable[[], datetime] | None = None,
        poll_seconds: float = POLL_SECONDS,
        exit_max_attempts: int = EXIT_MAX_ATTEMPTS,
        missing_table_seconds: float = MISSING_TABLE_RECHECK_SECONDS,
        max_concurrent_entries: int | None = None,
    ) -> None:
        # None means no limit and is for direct use in tests only. start() always passes the
        # configured api.outbox_max_concurrent_entries.
        if max_concurrent_entries is not None and max_concurrent_entries < 1:
            raise ValueError("max_concurrent_entries must be at least 1")
        self._entry_slots = (
            asyncio.Semaphore(max_concurrent_entries) if max_concurrent_entries else None
        )
        self._handle = handle_message
        self._path = db_path
        self._clock = clock or (lambda: datetime.now(UTC))
        self._poll = poll_seconds
        self._exit_cap = exit_max_attempts
        self._missing_wait = missing_table_seconds
        self._prepared = False
        self._recovered = False
        self._cutover_alerted = False
        self._ledger_failures: dict[int, int] = {}

    async def _io(self, fn: Callable, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs, path=self._path)

    # -- loop ----------------------------------------------------------------------------

    async def run(self) -> None:
        """Recover claims left by a dead run, then drain until cancelled. Never exits on error."""
        await self._start_up()
        logger.info("BreakingTrade outbox drain started")
        # Each pass runs as its own task: a pass whose entries wait for a slot must not hold
        # back the next poll, or a fresh exit or entry would be fetched only after the whole
        # batch ended. Claimed rows are not pending, so overlapping passes never share a row.
        passes: set[asyncio.Task] = set()
        try:
            while True:
                task = asyncio.create_task(self._guarded_pass())
                passes.add(task)
                task.add_done_callback(passes.discard)
                await asyncio.sleep(self._poll)
        finally:
            for task in passes:
                task.cancel()
            if passes:
                await asyncio.gather(*passes, return_exceptions=True)

    async def _guarded_pass(self) -> None:
        try:
            await self.drain_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("BreakingTrade outbox drain pass failed, will retry")

    async def _start_up(self) -> None:
        """Run prepare and recover until both succeed. Retries with a bounded backoff, forever.

        A locked database, a missing table or a ledger that is briefly busy must not end the
        drain: the engine would keep running with no BreakingTrade feed while the poller counts
        the queued rows as sent. Only cancellation leaves this loop.
        """
        delay = max(self._poll, 0.001)
        failures = 0
        while not (self._prepared and self._recovered):
            try:
                if not self._prepared:
                    await self._wait_for_signal_table()
                    await self._io(prepare)
                    self._prepared = True
                await self.recover()
                self._recovered = True
            except asyncio.CancelledError:
                raise
            except Exception:
                failures += 1
                logger.exception(f"BreakingTrade outbox start-up failed (attempt {failures})")
                if failures >= STARTUP_CRITICAL_AFTER:
                    logger.critical(
                        f"BreakingTrade outbox cannot start after {failures} attempts. No "
                        "BreakingTrade signal reaches the engine until it does. Still retrying."
                    )
                await asyncio.sleep(delay)
                delay = min(delay * 2, STARTUP_RETRY_MAX_SECONDS)

    async def _wait_for_signal_table(self) -> None:
        """Wait, without creating anything, until the poller has made the signal table.

        The poller owns the database file and its schema. A drain that created the file would
        leave an empty database and fail every 30 seconds. One WARNING, then a quiet re-check.
        A database that exists but cannot be read raises, and start-up logs it as before.
        """
        warned = False
        while (why := await self._io(signal_table_missing)) is not None:
            if not warned:
                logger.warning(
                    f"The BreakingTrade database has no signal table yet ({why}). No "
                    "BreakingTrade signal can reach the engine until the signal poller creates "
                    f"it. Checking again every {self._missing_wait:.0f} seconds."
                )
                warned = True
            await asyncio.sleep(self._missing_wait)
        if warned:
            logger.info("The BreakingTrade signal table now exists; the outbox drain continues")

    async def drain_once(self) -> int:
        """Claim and process every pending row now. Returns how many this call claimed."""
        self._cutover_alerted = False
        await self._io(adopt_unowned, now=self._clock())
        rows = await self._io(fetch_pending)
        claimed = []
        for row in rows:
            if await self._io(claim, row["id"], now=self._clock()):
                row["engine_attempts"] = (row.get("engine_attempts") or 0) + 1
                claimed.append(row)
        if claimed:
            # Concurrent, like the listener: a slow entry must not hold a TP exit behind it.
            # Entries start in outbox order and at most max_concurrent_entries run at once.
            results = await asyncio.gather(
                *(self._process_limited(r) for r in claimed), return_exceptions=True
            )
            for row, result in zip(claimed, results, strict=True):
                if isinstance(result, BaseException):
                    self._log_process_error(row, result)
        return len(claimed)

    async def _process_limited(self, row: dict) -> None:
        """Run one row. An entry first waits for a free slot (the semaphore wakes waiters FIFO).

        The server places orders one at a time, so a burst sent all at once queues there and the
        last order outlasts api.order_timeout. An exit never waits: closing risk comes first.
        """
        if self._entry_slots is None or _describe(row.get("message") or "")[0]:
            await self._process(row)
            return
        async with self._entry_slots:
            await self._process(row)

    @staticmethod
    def _log_process_error(row: dict, exc: BaseException) -> None:
        """Log an exception _process itself raised. Row states and retries are not touched."""
        exit_row = _describe(row.get("message") or "")[0]
        text = (
            f"Outbox row {row.get('id')} ({row.get('kind')} {row.get('strategy')} "
            f"{row.get('symbol')}) stopped with an unexpected error in the drain: "
            f"{type(exc).__name__}: {exc}"
        )
        log = logger.opt(exception=exc)
        if exit_row:
            log.critical(text)
        else:
            log.error(text)

    # -- one row -------------------------------------------------------------------------

    async def _process(self, row: dict) -> None:
        try:
            await self._decide(row)
        except asyncio.CancelledError:
            raise
        except Exception:
            if row.get("_dispatching") and _describe(row["message"])[0]:
                # The handler already ran: whether it sent is not provable here, so fail closed.
                logger.exception(f"Outbox row {row['id']} failed after its exit was dispatched")
                await self._unconfirm(row, "drain error after the exit was dispatched")
                return
            if row.get("_dispatching") and (row.get("_probe") or {}).get("entered"):
                # An entry whose order step was reached must never be released and resent.
                logger.exception(f"Outbox row {row['id']} failed after its entry reached the send")
                await self._unconfirm(
                    row, "drain error after the entry reached the order step", entry=True
                )
                return
            logger.exception(f"Outbox row {row['id']} failed unexpectedly; releasing the claim")
            await self._io(release, row["id"], "unexpected error before dispatch")

    async def _decide(self, row: dict) -> None:
        rid, channel = row["id"], row.get("engine_channel") or ""
        is_exit = _describe(row["message"])[0]
        try:
            origin = origin_of(row["created_at"])
        except Exception:
            await self._fail_unreadable(row, is_exit)
            return

        cutover = await self._io(cutover_of)
        cutover_at = None
        if cutover is not None:
            try:
                cutover_at = origin_of(cutover)
            except Exception:
                self._alert_cutover_unreadable(cutover)
                if not is_exit:
                    # Fail closed: without the cutover an old-poller entry cannot be told from a
                    # new one. An exit still goes ahead, because it only closes what is held.
                    await self._io(
                        finish,
                        rid,
                        FAILED,
                        "outbox cutover unreadable, entry not dispatched",
                        now=self._clock(),
                    )
                    return
        if cutover_at is not None and origin < cutover_at:
            logger.warning(
                f"Outbox row {rid} created {row['created_at']} is before the cutover {cutover}; "
                "expired without dispatch"
            )
            await self._io(
                finish, rid, EXPIRED, "created before the outbox cutover", now=self._clock()
            )
            return

        refusal = self._channel_refusal(channel)
        if refusal is None:
            refusal = await self._phase_refusal(channel)
            if refusal is not None:
                from signal_engine.intake.listener import _record_phase_decline

                logger.critical(f"[{channel}] SIGNAL REFUSED: {refusal}")
                _record_phase_decline(row["message"], channel, refusal, row.get("engine_sig_id"))
        if refusal is not None:
            logger.warning(f"Outbox row {rid} declined: {refusal}")
            await self._io(finish, rid, DECLINED, refusal, now=self._clock())
            return

        try:
            if not is_exit and row.get("engine_sig_id"):
                from signal_engine.engine import db

                if db.sig_id_exists(row["engine_sig_id"]):
                    self._ledger_failures.pop(rid, None)
                    await self._io(
                        finish, rid, CONSUMED, "sig_id already in the ledger", now=self._clock()
                    )
                    return

            if is_exit and (row.get("engine_attempts") or 0) > 1:
                # A retry. Only a failure proven to be before any order was sent ever reaches
                # here (_after_failure), so this only asks whether the ledger holds the exit.
                since = row.get("engine_claimed_at") or row["created_at"]
                if _exit_written_since(row["strategy"], row["symbol"], since, row["message"]):
                    self._ledger_failures.pop(rid, None)
                    await self._io(
                        finish, rid, CONSUMED, "exit already in the ledger", now=self._clock()
                    )
                    return
        except Exception:
            await self._ledger_unreadable(row, is_exit)
            return
        self._ledger_failures.pop(rid, None)

        await self._dispatch(row, is_exit, channel, origin)

    async def _ledger_unreadable(self, row: dict, is_exit: bool) -> None:
        """The ledger could not be read, so the row cannot be judged. Bounded, then fail closed.

        Below the bound the claim is released and the row is looked at again. At the bound an
        entry is finished 'failed' and an exit 'unconfirmed': an exit whose ledger state is
        unknown is never sent blind.
        """
        rid = row["id"]
        count = self._ledger_failures.get(rid, 0) + 1
        self._ledger_failures[rid] = count
        logger.exception(f"Outbox row {rid}: the ledger could not be read (failure {count})")
        logger.critical(
            f"OUTBOX LEDGER UNREADABLE: strategy={row['strategy']} symbol={row['symbol']} "
            f"row={rid} kind={row['kind']} failure={count} of {self._exit_cap}. The row cannot "
            "be checked against the trade ledger, so it is not sent."
        )
        if count < self._exit_cap:
            await self._io(release, rid, f"ledger unreadable (failure {count}), will look again")
            return
        self._ledger_failures.pop(rid, None)
        if is_exit:
            await self._unconfirm(row, "ledger unreadable, exit state unknown, not resent")
            return
        logger.critical(
            f"ENTRY NOT DISPATCHED: {row['strategy']} {row['symbol']} (outbox row {rid}). The "
            "trade ledger stayed unreadable, so the entry was dropped. No order was sent."
        )
        await self._io(
            finish, rid, FAILED, "ledger unreadable, entry not dispatched", now=self._clock()
        )

    @staticmethod
    def _forget_validator_key(row: dict) -> None:
        from signal_engine.intake.normalizer import normalize
        from signal_engine.intake.parser import parse
        from signal_engine.intake.validator import forget_duplicate

        signal = parse(normalize(row["message"]))
        if signal is not None:
            forget_duplicate(signal)

    def _alert_cutover_unreadable(self, cutover) -> None:
        """Log an unreadable cutover once per pass, not once per row."""
        if self._cutover_alerted:
            return
        self._cutover_alerted = True
        logger.opt(exception=True).critical(
            f"Outbox cutover {cutover!r} cannot be read. New entries are refused until it is "
            "repaired in outbox_meta; exits still go ahead."
        )

    async def _fail_unreadable(self, row: dict, is_exit: bool) -> None:
        """A row whose created_at cannot be read is finished 'failed', loudly, and skipped."""
        logger.exception(
            f"Outbox row {row['id']} has an unreadable created_at {row['created_at']!r}; "
            f"marked failed (strategy={row['strategy']} symbol={row['symbol']} "
            f"kind={row['kind']})"
        )
        if is_exit:
            logger.critical(
                f"EXIT NOT DISPATCHED: {row['strategy']} {row['symbol']} (outbox row {row['id']}) "
                "has an unreadable time stamp. The position may still be open."
            )
        await self._io(
            finish,
            row["id"],
            FAILED,
            "unreadable created_at, never dispatched",
            now=self._clock(),
        )

    def _channel_refusal(self, channel: str) -> str | None:
        entry = next((c for c in _cfg().telegram_channels if c.name == channel), None)
        if entry is None:
            return f"no channel named '{channel}' in config.yaml telegram.channels"
        if not entry.enabled:
            return f"channel '{channel}' is disabled in config.yaml, so no trade is taken from it"
        return None

    async def _phase_refusal(self, channel: str) -> str | None:
        from signal_engine.intake.listener import _channel_phase, _phase_mismatch

        return await _phase_mismatch(_channel_phase(channel))

    async def _dispatch(self, row: dict, is_exit: bool, channel: str, origin: datetime) -> None:
        from signal_engine.intake.listener import track_dispatch

        rid = row["id"]
        stale = freshness.stale_age(origin, _cfg().stale_signal_seconds, now=self._clock())
        text = dispatch_text(row, is_exit)
        install_send_probe()
        probe = {"entered": False}
        row["_probe"] = probe
        row["_dispatching"] = True
        task = None
        try:
            # Same shape as the listener: the origin rides along so dispatch_signal refuses a
            # stale ENTRY and exempts an EXIT. The pipeline task is shielded from cancellation.
            token = _SEND_PROBE.set(probe)
            try:
                with freshness.origin_scope(origin):
                    task = track_dispatch(self._handle(text), f"outbox [{channel}] row {rid}")
            finally:
                _SEND_PROBE.reset(token)
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if is_exit:
                await self._settle_cancelled_exit(row, origin, task, probe)
            raise
        except Exception as exc:
            # Pre-send only when the handler raised and the order function was never entered.
            await self._after_failure(row, is_exit, origin, exc, pre_send=not probe["entered"])
            return
        if stale is not None and not is_exit:
            await self._io(
                finish,
                rid,
                EXPIRED,
                f"entry stale by {stale:.0f}s, refused by the engine",
                now=self._clock(),
            )
            return
        await self._io(finish, rid, CONSUMED, "handed to the engine", now=self._clock())

    async def _settle_cancelled_exit(
        self, row: dict, origin: datetime, task: asyncio.Task | None, probe: dict
    ) -> None:
        """The drain was cancelled while an exit was in flight. Settle the row, never resend.

        The pipeline task is shielded, so it may still be running and may still send. The row is
        released only when the pipeline has finished and the order function was never entered.
        Every other case is 'unconfirmed' now, with its CRITICAL log, instead of 'claimed' until
        the next start. The write runs in a shielded task so a second cancel cannot cut it off.
        An entry is left to recover(), which judges it by its sig_id.
        """

        async def settle() -> None:
            finished = task is not None and task.done() and not task.cancelled()
            exc = task.exception() if finished else None
            full = _describe(row["message"])[1]
            if probe["entered"] or not finished:
                if self._exit_in_ledger(row):
                    await self._io(
                        finish, row["id"], CONSUMED, "exit already in the ledger", now=self._clock()
                    )
                    return
                why = (
                    "drain cancelled after the order step was reached"
                    if probe["entered"]
                    else "drain cancelled while the exit was running, outcome unknown"
                )
                await self._unconfirm(row, why, partial=not full)
            elif exc is not None:
                await self._after_failure(row, True, origin, exc, pre_send=True)
            else:
                await self._io(
                    finish, row["id"], CONSUMED, "handed to the engine", now=self._clock()
                )

        try:
            await asyncio.shield(asyncio.ensure_future(settle()))
        except (Exception, asyncio.CancelledError):
            logger.exception(f"Outbox row {row['id']}: the cancelled exit could not be settled")

    async def _after_failure(
        self,
        row: dict,
        is_exit: bool,
        origin: datetime,
        exc: Exception,
        pre_send: bool = False,
    ) -> None:
        """Settle a dispatch that raised.

        pre_send is True only when the order function was provably never entered. Anything else,
        including a caller that does not say, is treated as possibly sent (fail closed).
        """
        rid, attempts = row["id"], row.get("engine_attempts") or 1
        logger.opt(exception=exc).error(f"Outbox row {rid} dispatch raised: {exc}")
        if is_exit:
            if self._exit_in_ledger(row):
                # The exit sold and booked before it raised. It is done.
                logger.warning(
                    f"Outbox row {rid}: the attempt raised after the exit was booked; consumed"
                )
                await self._io(
                    finish, rid, CONSUMED, "exit already in the ledger", now=self._clock()
                )
                return
            full = _describe(row["message"])[1]
            if not pre_send:
                await self._unconfirm(row, "failed at or after the order step, not resent")
                return
            if not full:
                # A partial exit is never repeated, even before the send: an operator decides.
                await self._unconfirm(row, "partial exit raised, outcome unknown", partial=True)
                return
            if attempts >= self._exit_cap:
                logger.critical(
                    f"EXIT NOT DISPATCHED after {attempts} attempts: {row['strategy']} "
                    f"{row['symbol']} (outbox row {rid}). No exit order was sent. The protective "
                    "stop may already have been cancelled before the attempt, so the position "
                    "may be UNPROTECTED and may still be open. Check the broker now: close the "
                    "position by hand or place a stop."
                )
                self._forget_key_or_log(row)
                await self._io(
                    finish, rid, FAILED, f"gave up after {attempts} attempts", now=self._clock()
                )
                return
            try:
                # The failed attempt left the validator's duplicate key; the retry must not meet it.
                self._forget_validator_key(row)
            except Exception:
                logger.exception(f"Outbox row {rid}: the duplicate key could not be cleared")
                logger.critical(
                    f"EXIT NOT DISPATCHED: {row['strategy']} {row['symbol']} (outbox row {rid}). "
                    "No order was sent, but the retry cannot be queued. Close it by hand."
                )
                await self._io(finish, rid, FAILED, "duplicate key not cleared", now=self._clock())
                return
            await self._io(release, rid, f"attempt {attempts} raised before any order, will retry")
            return
        if not pre_send:
            if self._entry_in_ledger(row):
                logger.warning(f"Outbox row {rid}: the attempt raised after the entry was booked")
                await self._io(
                    finish, rid, CONSUMED, "entry already in the ledger", now=self._clock()
                )
                return
            # The order step was reached or cannot be ruled out: a retry could buy twice.
            await self._unconfirm(
                row, "raised at or after the order step, entry not resent", entry=True
            )
            return
        stale = freshness.stale_age(origin, _cfg().stale_signal_seconds, now=self._clock())
        if stale is not None:
            await self._io(
                finish, rid, EXPIRED, "dispatch failed and the entry went stale", now=self._clock()
            )
            return
        try:
            # The failed attempt left the validator's duplicate key; the retry must not meet it,
            # or it is answered IGNORED and the entry is silently lost.
            self._forget_validator_key(row)
        except Exception:
            logger.exception(f"Outbox row {rid}: the duplicate key could not be cleared")
            logger.critical(
                f"ENTRY NOT DISPATCHED: {row['strategy']} {row['symbol']} (outbox row {rid}). "
                "No order was sent, but the retry cannot be queued."
            )
            await self._io(finish, rid, FAILED, "duplicate key not cleared", now=self._clock())
            return
        await self._io(release, rid, f"attempt {attempts} raised before any order, will retry")

    @staticmethod
    def _entry_in_ledger(row: dict) -> bool:
        """True when the entry's sig_id is in the ledger. Unknown counts as not found."""
        from signal_engine.engine import db

        try:
            return bool(row.get("engine_sig_id")) and db.sig_id_exists(row["engine_sig_id"])
        except Exception:
            logger.exception(f"Outbox row {row['id']}: the ledger could not be read")
            return False

    @staticmethod
    def _exit_in_ledger(row: dict) -> bool:
        """True when a SUCCESS exit for this row is in the ledger. Unknown counts as not found."""
        since = row.get("engine_claimed_at") or row["created_at"]
        try:
            return _exit_written_since(row["strategy"], row["symbol"], since, row["message"])
        except Exception:
            logger.exception(f"Outbox row {row['id']}: the ledger could not be read")
            return False

    def _forget_key_or_log(self, row: dict) -> None:
        """At the cap, clear the duplicate key so a tp_watch re-queue is not answered IGNORED."""
        if not _describe(row["message"])[1]:
            return
        try:
            self._forget_validator_key(row)
        except Exception:
            logger.exception(f"Outbox row {row['id']}: the duplicate key could not be cleared")

    async def _unconfirm(
        self, row: dict, why: str, *, partial: bool = False, entry: bool = False
    ) -> None:
        """End a row 'unconfirmed' with a CRITICAL log that names it. Never resent.

        An exit may have sold and an entry may have bought: either way a person checks the broker.
        """
        rid = row["id"]
        level = _tp_level(row["message"]) or "-"
        held = "unknown"
        try:
            from signal_engine.engine import main

            pos = main.tracker.find_position(row["symbol"], row["strategy"])
            if pos is not None:
                side = getattr(getattr(pos, "direction", None), "value", pos.direction)
                held = f"{pos.quantity} {side}"
            else:
                held = "none tracked"
        except Exception:
            logger.exception(f"Outbox row {rid}: the tracked position could not be read")
        if entry:
            logger.critical(
                f"ENTRY UNCONFIRMED: strategy={row['strategy']} symbol={row['symbol']} "
                f"side={_entry_side(row['message'])} row={rid} "
                f"sig_id={row.get('engine_sig_id') or '-'} kind={row['kind']} "
                f"attempts={row.get('engine_attempts') or 1} "
                f"claimed={row.get('engine_claimed_at') or '-'} tracked_position={held} "
                f"reason={why}. The engine may or may not have bought, so the entry is NOT "
                "repeated. Check the broker position for this strategy and symbol and close it "
                "by hand if it is open and unwanted."
            )
            await self._io(
                finish, rid, UNCONFIRMED, f"{why[:150]}{TRACKED_MARKER}{held}", now=self._clock()
            )
            return
        head = "PARTIAL EXIT UNCONFIRMED" if partial else "EXIT UNCONFIRMED"
        logger.critical(
            f"{head}: strategy={row['strategy']} symbol={row['symbol']} tracked_position={held} "
            f"sig_id={row.get('engine_sig_id') or '-'} level={level} kind={row['kind']} "
            f"row={rid} attempts={row.get('engine_attempts') or 1} reason={why}. The engine may "
            "or may not have sold, so the exit is NOT repeated. Check the broker position for "
            "this strategy and symbol and close it by hand if it is still open."
        )
        await self._io(
            finish, rid, UNCONFIRMED, f"{why[:150]}{TRACKED_MARKER}{held}", now=self._clock()
        )

    # -- crash recovery ------------------------------------------------------------------

    def _owned_by_live_run(self, row: dict) -> bool:
        """True when another live engine run holds this claim (so it is not a dead run's)."""
        owner = row.get("engine_owner")
        if not owner:
            return False  # claimed before owners were recorded: no live run can be holding it
        if owner == RUN_ID:
            return False  # this run's own claim cannot be in flight at start-up
        if not owner_alive(owner):
            return False
        claimed = row.get("engine_claimed_at") or row["created_at"]
        age = (self._clock() - origin_of(claimed)).total_seconds()
        return age <= CLAIM_MAX_AGE_SECONDS

    async def recover(self) -> dict:
        """Settle rows a dead run left 'claimed'. See the module docstring for the rule."""
        from signal_engine.engine import db

        counts = {CONSUMED: 0, PENDING: 0, EXPIRED: 0, UNCONFIRMED: 0, FAILED: 0}
        for row in await self._io(fetch_claimed):
            rid = row["id"]
            is_exit, full_exit, _ = _describe(row["message"])
            try:
                origin_of(row["created_at"])
                if row.get("engine_claimed_at"):
                    origin_of(row["engine_claimed_at"])
            except Exception:
                await self._fail_unreadable(row, is_exit)
                counts[FAILED] += 1
                continue
            if self._owned_by_live_run(row):
                logger.warning(
                    f"Outbox row {rid} is claimed by a running engine ({row.get('engine_owner')}); "
                    "left alone"
                )
                continue
            since = row.get("engine_claimed_at") or row["created_at"]
            if is_exit:
                if _exit_written_since(row["strategy"], row["symbol"], since, row["message"]):
                    await self._io(
                        finish,
                        rid,
                        CONSUMED,
                        "recovered: exit found in the ledger",
                        now=self._clock(),
                    )
                    counts[CONSUMED] += 1
                else:
                    # No durable proof the claimed attempt stopped before the order step, and
                    # none can exist (a crash can land after the send, before any write). Fail
                    # closed whether the exit is full or partial.
                    await self._unconfirm(
                        row, "claimed by a dead run, not in the ledger", partial=not full_exit
                    )
                    counts[UNCONFIRMED] += 1
                continue
            if row.get("engine_sig_id") and db.sig_id_exists(row["engine_sig_id"]):
                await self._io(
                    finish,
                    rid,
                    CONSUMED,
                    "recovered: sig_id found in the ledger",
                    now=self._clock(),
                )
                counts[CONSUMED] += 1
            else:
                # Claimed, not in the ledger: the order may have gone out before the dead run
                # wrote it, and nothing durable can prove otherwise. Never released, never
                # redispatched, however fresh. An operator checks the broker position.
                await self._unconfirm(
                    row,
                    "restart recovery: claimed entry not in the ledger, order may have been sent",
                    entry=True,
                )
                counts[UNCONFIRMED] += 1
        if any(counts.values()):
            logger.warning(f"Outbox recovery settled claimed rows: {counts}")
        return counts


def start(handle_message: Callable) -> asyncio.Task:
    """Start the drain as a task beside the listener. The caller cancels it on shutdown."""
    drain = OutboxDrain(
        handle_message, max_concurrent_entries=_cfg().outbox_max_concurrent_entries
    )
    task = asyncio.create_task(drain.run(), name="breakingtrade-outbox-drain")
    task.add_done_callback(_log_end)
    return task


def _log_end(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.opt(exception=exc).critical(
            "BreakingTrade outbox drain stopped unexpectedly. No BreakingTrade signal will "
            "reach the engine until it is restarted."
        )


_DEAD_STATUSES = frozenset({"cancelled", "canceled", "rejected", "expired"})
_COMPLETE_STATUSES = frozenset({"complete", "completed", "filled"})


def _parse_qty(text: str) -> int | None:
    """A non-negative whole number from the command line, else None (no float, no sign, no blank)."""
    raw = str(text).strip()
    return int(raw) if raw.isascii() and raw.isdigit() else None


def resolve_entry_hold(
    row_id: int, symbol: str, exchange: str, order_id: str, status: str, filled_qty: str,
    note: str, confirm_none: bool = False, trades_db: str | None = None,
) -> tuple[bool, str]:
    """Record an operator's reconciliation of an unresolved late-entry hold in its TIMEOUT row.

    Returns (ok, message). Refuses (and the hold stays) when any evidence is missing, unknown or
    contradictory. Sends nothing, adopts nothing: the running engine reads the resolution at its
    next sweep and releases the slot; a confirmed fill stays an unresolved (manual) exposure.
    """
    import getpass
    from datetime import datetime as _dt

    from signal_engine.engine import db
    from signal_engine.common.timeutils import IST

    if trades_db:
        db._DB_PATH = trades_db
    note = (note or "").strip()
    order_id = (order_id or "").strip()
    status_l = (status or "").strip().lower()
    if not note:
        return False, "refused: --note must record the evidence (what you saw at the broker)"
    if not order_id:
        return False, "refused: --order-id is required (a broker order id, or NONE with --confirm-none)"
    if status_l not in _DEAD_STATUSES | _COMPLETE_STATUSES:
        return False, (
            f"refused: --status {status!r} is not a final broker status "
            "(cancelled, rejected, expired, complete); a working order is not a resolution"
        )
    qty = _parse_qty(filled_qty)
    if qty is None:
        return False, "refused: --filled-qty must be a whole number >= 0 as read from the broker"
    hold = db.get_timeout_hold(row_id)
    if hold is None or hold.get("resolution"):
        return False, f"refused: row {row_id} is not an unresolved entry hold"
    if str(hold.get("symbol", "")).upper() != (symbol or "").strip().upper() or str(
        hold.get("exchange", "")
    ).upper() != (exchange or "").strip().upper():
        return False, (
            f"refused: row {row_id} is {hold.get('symbol')} on {hold.get('exchange')}, not "
            f"{symbol} on {exchange}"
        )
    if qty > int(hold.get("quantity") or 0):
        return False, f"refused: filled {qty} exceeds the held order quantity {hold.get('quantity')}"
    if order_id.upper() == "NONE":
        if not confirm_none:
            return False, "refused: NONE (no order exists at the broker) needs --confirm-none"
        if qty != 0 or status_l not in _DEAD_STATUSES:
            return False, "refused: NONE needs a dead status and --filled-qty 0"
    else:
        if confirm_none:
            return False, "refused: --confirm-none contradicts a supplied --order-id"
        if status_l in _COMPLETE_STATUSES and qty != int(hold.get("quantity") or 0):
            return False, "refused: a complete order must show filled-qty equal to the order quantity"
    if status_l in _COMPLETE_STATUSES and qty == 0:
        return False, "refused: status complete contradicts filled-qty 0"
    resolution = {
        "order_id": order_id, "status": status_l, "filled_qty": qty, "note": note,
        "operator": getpass.getuser(), "at": _dt.now(IST).replace(microsecond=0).isoformat(),
    }
    if not db.record_timeout_resolution(row_id, resolution):
        return False, f"refused: row {row_id} could not be updated (not an unresolved entry hold)"
    kept = ""
    if qty > 0:
        entry_side = str(hold.get("side") or "").upper()
        close_side = "SELL" if entry_side == "BUY" else "BUY" if entry_side == "SELL" else "<opposite of the entry>"
        kept = (
            "\n\n*** WARNING: THIS POSITION REMAINS UNTRACKED MANUAL EXPOSURE WITH NO STOP. ***\n"
            f"Resolving only releases the entry slot. The engine does NOT adopt the {qty} filled "
            f"{symbol.upper()} shares, places NO stop, will NOT close it, and the time exit skips it. "
            "The (exchange, symbol) stays UNRESOLVED until a startup positionbook shows it flat.\n"
            "CLOSE IT BY HAND NOW, at the broker, for this quantity only (never an account-wide square-off, "
            "other strategies may hold the symbol):\n"
            f"  1. Read the broker position for {symbol.upper()} on {str(exchange).upper()} "
            f"(product {hold.get('product') or '<as entered>'}): confirm the net still includes these {qty}.\n"
            f"  2. Place a MARKET {close_side} {qty} {symbol.upper()} exchange={str(exchange).upper()} "
            f"product={hold.get('product') or '<as entered>'} in the broker app or OpenAlgo UI.\n"
            "  3. Re-read the position book to confirm it is flat for this order."
        )
    return True, (
        f"Row {row_id} resolved by {resolution['operator']} at {resolution['at']}. The running "
        f"engine releases the entry slot at its next sweep (about 30 s). Nothing was sent.{kept}"
    )


def main(argv: list[str] | None = None) -> int:
    """`--resolve ROW --symbol SYMBOL --note TEXT`: record that an operator checked an order.

    `--resolve-entry ROW ...` reconciles an unresolved late-entry hold (see resolve_entry_hold).
    """
    parser = argparse.ArgumentParser(
        prog="python -m signal_engine.intake.ingest_outbox",
        description="Mark an 'unconfirmed' order (entry or exit) as checked by hand. Sends nothing.",
    )
    parser.add_argument("--resolve", type=int, default=None, metavar="ROW_ID")
    parser.add_argument("--resolve-entry", type=int, default=None, metavar="ROW_ID",
                        help="reconcile an unresolved late-entry hold (trades.db TIMEOUT row)")
    parser.add_argument("--exchange", default="", help="--resolve-entry: the exchange of the held entry")
    parser.add_argument("--order-id", default="", help="--resolve-entry: broker order id, or NONE")
    parser.add_argument("--status", default="", help="--resolve-entry: final broker status")
    parser.add_argument("--filled-qty", default="", help="--resolve-entry: filled quantity read at the broker")
    parser.add_argument("--confirm-none", action="store_true",
                        help="--resolve-entry NONE: you checked that no such order exists")
    parser.add_argument("--trades-db", default=None, help="trades.db (default: the live one)")
    parser.add_argument(
        "--symbol", required=True, help="the symbol on that row; guards against a mistyped row id"
    )
    parser.add_argument(
        "--confirm-no-symbol",
        action="store_true",
        help="needed only when the row has no recorded symbol: you checked the --symbol position",
    )
    parser.add_argument("--note", required=True, help="what you found at the broker")
    parser.add_argument("--db-path", default=None, help="breakingtrade.db (default: the live one)")
    args = parser.parse_args(argv)
    if args.resolve_entry is not None:
        if args.resolve is not None:
            parser.error("use --resolve or --resolve-entry, not both")
        ok, message = resolve_entry_hold(
            args.resolve_entry, args.symbol, args.exchange, args.order_id, args.status,
            args.filled_qty, args.note, confirm_none=args.confirm_none, trades_db=args.trades_db,
        )
        sys.stdout.write(message + "\n")
        return 0 if ok else 1
    if args.resolve is None:
        parser.error("one of --resolve or --resolve-entry is required")
    if not args.note.strip():
        parser.error("--note must say what you found at the broker")
    target = args.db_path or DB_PATH
    try:
        shown = fetch_unconfirmed(args.db_path)
        migrated = shown is not None and _retrying(
            lambda conn: "engine_resolved_at" in _columns(conn), target, read_only=True
        )
    except sqlite3.Error:
        logger.exception("The outbox could not be read for --resolve")
        shown, migrated = None, False
    if shown is None:
        sys.stdout.write(
            f"Nothing was changed: the outbox database {target} was not found or cannot be "
            "read. Check the path.\n"
        )
        return 1
    row = next((r for r in shown if r["id"] == args.resolve), None)
    if row is None or not migrated:
        sys.stdout.write(
            f"Row {args.resolve} was not changed: it is not an unresolved unconfirmed order "
            "(entry or exit), or the outbox has not been migrated yet. Nothing was sent and "
            "nothing was altered.\n"
        )
        return 1
    stored = (row["symbol"] or "").strip()
    if stored and stored.lower() != args.symbol.strip().lower():
        sys.stdout.write(
            f"Row {args.resolve} was not changed: it is for {row['symbol']}, not "
            f"{args.symbol}. Check the row id in the unconfirmed orders report.\n"
        )
        return 1
    if not stored and not args.confirm_no_symbol:
        sys.stdout.write(
            f"Row {args.resolve} was not changed: it has no recorded symbol, so {args.symbol} "
            "cannot be checked against it. Check the broker position for that symbol yourself. "
            "Then run the same command again with --confirm-no-symbol. Nothing was sent and "
            "nothing was altered.\n"
        )
        return 1
    if resolve_unconfirmed(
        args.resolve,
        args.note.strip(),
        path=args.db_path,
        symbol=args.symbol,
        confirm_no_symbol=args.confirm_no_symbol,
    ):
        sys.stdout.write(
            f"Row {args.resolve} is marked resolved. Nothing was sent. The order is still never "
            "sent again.\n"
        )
        return 0
    sys.stdout.write(
        f"Row {args.resolve} was not changed: it is not an unresolved unconfirmed order "
        "(entry or exit).\n"
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
