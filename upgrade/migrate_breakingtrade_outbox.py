#!/usr/bin/env python
"""
BreakingTrade Engine Outbox Migration for OpenAlgo signal_engine

BreakingTrade trade signals and TP exits now reach the engine through the `outbox` table (named
`alerts` before the 2026-12 rename, see signal_engine/intake/breakingtrade_tables.py) of
signal_engine/data/breakingtrade.db instead of a Telegram channel (see
signal_engine/intake/ingest_outbox.py). This migration:

  0. renames snapshots -> poll_data and alerts -> outbox when the file still has the old names,
  1. adds the outbox columns to `outbox` (engine_status, engine_channel, engine_dedupe_key,
     engine_sig_id, engine_claimed_at, engine_consumed_at, engine_attempts, engine_note, engine_owner, engine_resolved_at,
     engine_resolved_note),
  2. creates the unique dedupe index, the open-row index and the `outbox_meta` table,
  3. records the cutover time (once), and
  4. marks every undelivered signal row created before the cutover 'expired' WITHOUT dispatch,
     so the engine never trades a signal Telegram failed to deliver days ago.

A row Telegram delivered (delivered = 1) and a row the outbox already owns are never touched.
Idempotent and safe to re-run. The poller and the engine apply the same schema on their own
connections, so running this first or second gives the same result.

Usage:
    cd upgrade
    uv run migrate_breakingtrade_outbox.py                 # Apply
    uv run migrate_breakingtrade_outbox.py --status        # What would change
    uv run migrate_breakingtrade_outbox.py --db-path /path/to/breakingtrade.db

Migration: 015
Created: 2026-11-30
"""

import argparse
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from signal_engine.intake import breakingtrade_tables, ingest_outbox  # noqa: E402

MIGRATION_NAME = "breakingtrade_outbox"
MIGRATION_VERSION = "015"


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _has_outbox(conn: sqlite3.Connection) -> bool:
    return _has_table(conn, ingest_outbox.SIGNAL_TABLE)


def status(conn: sqlite3.Connection) -> str:
    legacy = [old for old in breakingtrade_tables.LEGACY_NAMES if _has_table(conn, old)]
    if legacy:
        return (
            f"{MIGRATION_NAME}: table rename pending ({', '.join(legacy)}); run without --status "
            "or start the poller/engine to apply it"
        )
    if not _has_outbox(conn):
        return f"{MIGRATION_NAME}: no outbox table yet; nothing to migrate"
    info = ingest_outbox.schema_status(conn)
    return (
        f"{MIGRATION_NAME}: missing columns: {info['missing_columns'] or 'none'}; "
        f"cutover: {info['cutover_at'] or 'not set'}; "
        f"undelivered signal rows to expire: {info['rows_to_expire']}"
    )


def run(db_path: str, status_only: bool = False) -> int:
    if not os.path.exists(db_path):
        print(f"{MIGRATION_NAME}: {db_path} not found; nothing to migrate")
        return 0
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        if status_only:
            print(status(conn))
            return 0
        renamed = breakingtrade_tables.migrate(conn)
        if renamed["renamed"] or renamed["dropped_empty"]:
            print(f"{MIGRATION_NAME}: table rename {renamed}")
        if not _has_outbox(conn):
            print(status(conn))
            return 0
        result = ingest_outbox.ensure_schema(conn)
        # ensure_schema expires only on the call that sets the cutover. Run it again so a
        # database whose cutover was set earlier still gets any late old rows settled.
        late = 0 if result["cutover_set"] else ingest_outbox.expire_historical(conn)
        conn.commit()
        print(
            f"{MIGRATION_NAME}: added columns {result['added'] or 'none'}; "
            f"cutover {'set' if result['cutover_set'] else 'already set'}; "
            f"expired {result['expired'] + late} undelivered row(s) without dispatch"
        )
        return 0
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="BreakingTrade engine outbox migration")
    parser.add_argument("--status", action="store_true", help="Report what would change")
    parser.add_argument("--db-path", default=ingest_outbox.DB_PATH, help="breakingtrade.db path")
    args = parser.parse_args()
    return run(args.db_path, args.status)


if __name__ == "__main__":
    sys.exit(main())
