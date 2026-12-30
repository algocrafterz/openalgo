"""One-time rename of two tables in data/breakingtrade.db: snapshots -> poll_data, alerts -> outbox.

WHY HERE. Two processes open the file: the BreakingTrade poller (store._connect, alerts._connect)
and the engine's outbox drain (ingest_outbox.signal_table_missing / prepare). Each runs its own
CREATE TABLE IF NOT EXISTS script. If one of them ran its script before the rename, it would
create an empty `outbox` beside the old `alerts` and the next writer would split the data. So every
one of those connect paths calls migrate() FIRST, and this module has no imports from the rest of
the package so the engine can call it without pulling in the poller.

WHAT IT DOES (all in one BEGIN IMMEDIATE transaction, so a crash leaves the old state):
  * old table only            -> ALTER TABLE old RENAME TO new, and the idx_<old>_* indexes are
                                 recreated as idx_<new>_* (SQLite cannot rename an index; DROP +
                                 CREATE inside the same transaction). The PRIMARY KEY autoindex is
                                 renamed by SQLite itself.
  * old and new, new empty    -> DROP the empty new table, then rename the old one as above.
  * old and new, old empty    -> DROP the empty old table (an artifact; nothing is lost).
  * old and new, both rows    -> TableRenameConflict, nothing changed (every pair is checked
                                 before any change, so a conflict on one table blocks both).
  * new only / neither        -> nothing (the fast path is one read of sqlite_master).

RACES. The poller and the engine can start at the same moment. The write lock is taken with
BEGIN IMMEDIATE, retried from Python until `wait_seconds` (the drain's connections use a 0.1 s
busy timeout), and the state is read again INSIDE the transaction, so the second process finds
the work done and commits nothing.
"""

from __future__ import annotations

import re
import sqlite3
import time

from loguru import logger

#: (old name, new name). The order is the order of the work and of the result lists.
RENAMES = (("snapshots", "poll_data"), ("alerts", "outbox"))
LEGACY_NAMES = tuple(old for old, _ in RENAMES)

_DEFAULT_WAIT_SECONDS = 120.0
_RETRY_SLEEP = 0.05


class TableRenameConflict(RuntimeError):
    """Both the old and the new table hold rows; an operator has to decide which to keep."""


def _busy(exc: sqlite3.OperationalError) -> bool:
    text = str(exc)
    return "locked" in text or "busy" in text


def _legacy_present(conn: sqlite3.Connection) -> bool:
    marks = ",".join("?" for _ in LEGACY_NAMES)
    return (
        conn.execute(
            f"SELECT 1 FROM sqlite_master WHERE type = 'table' AND name IN ({marks}) LIMIT 1",
            LEGACY_NAMES,
        ).fetchone()
        is not None
    )


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _has_rows(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone() is not None  # noqa: S608


def _plan(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """[(action, old, new)] for every pair, or TableRenameConflict before anything changes."""
    tables = _tables(conn)
    plan = []
    for old, new in RENAMES:
        if old not in tables:
            continue
        if new not in tables:
            plan.append(("rename", old, new))
        elif not _has_rows(conn, new):
            plan.append(("drop_new_then_rename", old, new))
        elif not _has_rows(conn, old):
            plan.append(("drop_old", old, new))
        else:
            raise TableRenameConflict(
                f"breakingtrade.db holds both '{old}' and '{new}' with rows. Nothing was renamed. "
                f"Stop the poller and the engine, keep one of the two (the backup has the old "
                f"state), and start again."
            )
    return plan


def _rename_indexes(conn: sqlite3.Connection, old: str, new: str) -> list[str]:
    """Recreate every idx_<old>_* index of the (already renamed) table as idx_<new>_*."""
    done = []
    prefix = f"idx_{old}_"
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ? "
        "AND sql IS NOT NULL",
        (new,),
    ).fetchall()
    for name, sql in rows:
        if not name.startswith(prefix):
            continue
        new_name = f"idx_{new}_" + name[len(prefix) :]
        new_sql, n = re.subn(
            r"(\bINDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?)[\"`\[]?" + re.escape(name) + r"[\"`\]]?",
            lambda m, nn=new_name: m.group(1) + nn,
            sql,
            count=1,
            flags=re.IGNORECASE,
        )
        if n != 1:
            raise RuntimeError(f"cannot rewrite the definition of index {name}: {sql}")
        conn.execute(f'DROP INDEX "{name}"')
        conn.execute(new_sql)
        done.append(f"{name}->{new_name}")
    return done


def _apply(conn: sqlite3.Connection, plan: list[tuple[str, str, str]]) -> dict:
    result: dict = {"renamed": [], "dropped_empty": [], "indexes": []}
    for action, old, new in plan:
        if action == "drop_old":
            conn.execute(f'DROP TABLE "{old}"')
            result["dropped_empty"].append(old)
            continue
        if action == "drop_new_then_rename":
            conn.execute(f'DROP TABLE "{new}"')
            result["dropped_empty"].append(new)
        conn.execute(f'ALTER TABLE "{old}" RENAME TO "{new}"')
        result["renamed"].append(f"{old}->{new}")
        result["indexes"].extend(_rename_indexes(conn, old, new))
    return result


def migrate(conn: sqlite3.Connection, wait_seconds: float = _DEFAULT_WAIT_SECONDS) -> dict:
    """Rename the legacy tables if they are still there. Idempotent and race-safe.

    Returns {"renamed": [...], "dropped_empty": [...], "indexes": [...]} (all empty when there
    was nothing to do). Raises TableRenameConflict when both names hold rows, and the last
    busy error when the write lock could not be taken within `wait_seconds`.
    """
    nothing = {"renamed": [], "dropped_empty": [], "indexes": []}
    if not _legacy_present(conn):
        return nothing
    if conn.in_transaction:
        conn.commit()
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            conn.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError as exc:
            if not _busy(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(_RETRY_SLEEP)
    try:
        plan = _plan(conn)  # read again under the write lock: the other process may have won
        result = _apply(conn, plan) if plan else nothing
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    if plan:
        logger.warning(f"breakingtrade.db table rename done: {result}")
    return result
