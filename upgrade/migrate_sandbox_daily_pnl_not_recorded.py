#!/usr/bin/env python3
"""
Migration: mark catch-up sandbox daily P&L figures as not recorded

The Sandbox "My P&L" date-wise history reads sandbox_daily_pnl. Two writers
fill it:

- The 23:59 IST job (sandbox/squareoff_thread.py) stores the day's realized
  P&L from the funds row, plus the unrealized P&L of open positions and
  holdings. Its rows are the day's figures and this migration never touches
  them.

- The startup catch-up (sandbox/catch_up_processor.py), for a day the 23:59
  job missed, stored "all-time realized minus today's realized" as the day's
  realized P&L. The daily reset runs before it, so "today's" was already 0 and
  the stored figure was the all-time cumulative realized P&L, not the day's.
  It also stored both unrealized figures as 0 and total MTM equal to the
  realized figure. The catch-up now stores these figures as NULL.

This migration sets the four P&L figures (realized, positions unrealized,
holdings unrealized, total MTM) of the old catch-up rows to NULL. The history
page and its CSV export show NULL as "Not recorded". Nothing is estimated or
rebuilt: a day's figure that was never recorded stays unrecorded.

A row is an old catch-up row only when its full signature matches:

- it was not created in the 23:59 IST job's window, 18:29:00 to 18:35:00 UTC
  on its own date (created_at is UTC; the job may fire up to 300 seconds late);
- its realized P&L is set and equals its total MTM;
- both unrealized figures are 0.

Every other row is left alone. The charges, balances and portfolio value of a
catch-up row are kept: the charges are the sum of that day's recorded trade
charges, not a reconstruction.

Before any change, the rows to change are written to a JSON file beside the
database, and nothing changes if that file cannot be written and read back.
Each update is guarded on the row's old values, so a row edited since the
check is not overwritten.

This migration is idempotent - safe to run multiple times. A row already
marked has NULL realized P&L and no longer matches the signature.

Usage:
    cd upgrade
    uv run migrate_sandbox_daily_pnl_not_recorded.py           # Apply migration
    uv run migrate_sandbox_daily_pnl_not_recorded.py --status  # Check status without changing anything
"""

import argparse
import json
import os
import sys
from datetime import datetime, timedelta

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

sys.path.insert(0, PROJECT_ROOT)
# Register the app's SQLite pragmas on this process's engines, so a migration
# waits the same 15s for a write lock the running app does instead of the
# sqlite3 default of 5s (GitHub issue #1726).
import _pragmas  # noqa: F401,E402

from utils.logging import get_logger  # noqa: E402

logger = get_logger(__name__)

TABLE = "sandbox_daily_pnl"

#: The figures the catch-up could not know. NULL is "not recorded".
NOT_RECORDED_COLUMNS = (
    "realized_pnl",
    "positions_unrealized_pnl",
    "holdings_unrealized_pnl",
    "total_mtm",
)

#: The 23:59 IST job writes inside this window of the row's own date, in UTC.
CRON_WINDOW_START = timedelta(hours=18, minutes=29)
CRON_WINDOW_END = timedelta(hours=18, minutes=35)

EXPORT_PREFIX = "sandbox_daily_pnl_catch_up_rows"


def resolve_sqlite_path(db_url):
    """Make a relative sqlite:/// path absolute against the project root.

    Args:
        db_url: The database URL.

    Returns:
        str: The URL with any relative SQLite path made absolute.
    """
    prefix = "sqlite:///"
    if not db_url.startswith(prefix):
        return db_url
    path = db_url[len(prefix) :]
    if not path or path == ":memory:" or os.path.isabs(path):
        return db_url
    return prefix + os.path.join(PROJECT_ROOT, path)


def get_database_url():
    """The sandbox database this instance uses.

    Returns:
        str: The SQLAlchemy URL.
    """
    from dotenv import load_dotenv

    load_dotenv(os.path.join(PROJECT_ROOT, ".env"))
    return resolve_sqlite_path(os.getenv("SANDBOX_DATABASE_URL", "sqlite:///db/sandbox.db"))


def sqlite_file(db_url):
    """The file a sqlite URL points at, or None for any other backend.

    Args:
        db_url: The database URL.

    Returns:
        str | None: The file path.
    """
    prefix = "sqlite:///"
    if not db_url.startswith(prefix):
        return None
    path = db_url[len(prefix) :]
    return path if path and path != ":memory:" else None


def _parse_datetime(value):
    if isinstance(value, datetime):
        return value
    text_value = str(value).replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text_value, fmt)
        except ValueError:
            continue
    return None


def _parse_date(value):
    parsed = _parse_datetime(f"{str(value)[:10]} 00:00:00")
    return parsed


def _cents(value):
    """A stored money figure in whole paise, or None when it is NULL."""
    if value is None:
        return None
    return round(float(value) * 100)


def is_cron_row(row):
    """Whether the 23:59 IST job wrote this row.

    Args:
        row: A mapping with date and created_at.

    Returns:
        bool: True when created_at falls in the job's window on the row's date.
    """
    day = _parse_date(row["date"])
    created = _parse_datetime(row["created_at"])
    if day is None or created is None:
        return False
    return day + CRON_WINDOW_START <= created < day + CRON_WINDOW_END


def is_old_catch_up_row(row):
    """Whether this row carries the old catch-up signature.

    Args:
        row: A mapping with the sandbox_daily_pnl columns.

    Returns:
        bool: True for a catch-up row whose P&L figures are still set.
    """
    if is_cron_row(row):
        return False
    realized = _cents(row["realized_pnl"])
    if realized is None:
        return False
    return (
        _cents(row["total_mtm"]) == realized
        and _cents(row["positions_unrealized_pnl"]) == 0
        and _cents(row["holdings_unrealized_pnl"]) == 0
    )


def classify(rows):
    """Sort rows into cron, catch-up to mark, already marked, and other.

    Args:
        rows: Mappings with the sandbox_daily_pnl columns.

    Returns:
        dict[str, list]: Keys cron, to_mark, not_recorded, other.
    """
    groups = {"cron": [], "to_mark": [], "not_recorded": [], "other": []}
    for row in rows:
        if is_cron_row(row):
            groups["cron"].append(row)
        elif row["realized_pnl"] is None:
            groups["not_recorded"].append(row)
        elif is_old_catch_up_row(row):
            groups["to_mark"].append(row)
        else:
            groups["other"].append(row)
    return groups


def load_rows(engine):
    """Every sandbox_daily_pnl row, or None when the table does not exist."""
    from sqlalchemy import inspect, text

    if TABLE not in set(inspect(engine).get_table_names()):
        return None
    columns = ("id", "user_id", "date", *NOT_RECORDED_COLUMNS, "created_at")
    with engine.connect() as conn:
        result = conn.execute(text(f"SELECT {', '.join(columns)} FROM {TABLE} ORDER BY date, id"))
        return [dict(row._mapping) for row in result]


def nullable_problem(engine):
    """A column that cannot hold NULL, or None when all four can."""
    from sqlalchemy import inspect

    for column in inspect(engine).get_columns(TABLE):
        if column["name"] in NOT_RECORDED_COLUMNS and not column.get("nullable", True):
            return column["name"]
    return None


def export_rows(db_path, rows):
    """Write the rows about to change to a JSON file and read it back.

    Args:
        db_path: The sandbox database file; the export goes beside it.
        rows: The rows to export.

    Returns:
        str: The export path.
    """
    directory = os.path.dirname(os.path.abspath(db_path)) if db_path else PROJECT_ROOT
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(directory, f"{EXPORT_PREFIX}-{stamp}.json")
    payload = {"table": TABLE, "rows": rows}
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, default=str)
    with open(path, encoding="utf-8") as handle:
        if len(json.load(handle)["rows"]) != len(rows):
            raise OSError("the export did not read back complete")
    return path


def mark_not_recorded(engine, rows):
    """Set the four P&L figures of the given rows to NULL.

    Each update is guarded on the row's old values and signature, so a row
    edited since it was read is not changed.

    Returns:
        int: The number of rows changed.
    """
    from sqlalchemy import text

    changed = 0
    statement = text(
        f"UPDATE {TABLE} SET "
        + ", ".join(f"{column} = NULL" for column in NOT_RECORDED_COLUMNS)
        + " WHERE id = :id AND realized_pnl = :realized AND total_mtm = :total_mtm"
        " AND positions_unrealized_pnl = 0 AND holdings_unrealized_pnl = 0"
    )
    with engine.begin() as conn:
        for row in rows:
            result = conn.execute(
                statement,
                {"id": row["id"], "realized": row["realized_pnl"], "total_mtm": row["total_mtm"]},
            )
            changed += result.rowcount
    return changed


def _summary(groups):
    return (
        f"23:59 rows {len(groups['cron'])}, catch-up rows to mark {len(groups['to_mark'])}, "
        f"already not recorded {len(groups['not_recorded'])}, other rows left alone "
        f"{len(groups['other'])}"
    )


def main(argv=None):
    """Entry point.

    Returns:
        int: 0 on success, 1 on failure.
    """
    parser = argparse.ArgumentParser(
        description="Mark the P&L figures of old catch-up sandbox daily snapshots as not recorded"
    )
    parser.add_argument(
        "--status", action="store_true", help="Report what would change without changing it"
    )
    args = parser.parse_args(argv)

    db_url = get_database_url()
    path = sqlite_file(db_url)
    if path is not None and not os.path.exists(path):
        logger.info("No sandbox database yet. Nothing to change.")
        return 0

    from database.engine_factory import create_db_engine

    engine = create_db_engine(db_url)
    try:
        rows = load_rows(engine)
        if rows is None:
            logger.info(f"No {TABLE} table yet. Nothing to change.")
            return 0
        groups = classify(rows)

        if args.status:
            logger.info(f"Sandbox daily P&L catch-up rows: {len(rows)} rows. {_summary(groups)}")
            if groups["to_mark"]:
                dates = ", ".join(str(row["date"])[:10] for row in groups["to_mark"])
                logger.info(f"Would mark as not recorded: {dates}")
            else:
                logger.info("Nothing to change.")
            return 0

        if not groups["to_mark"]:
            logger.info(f"[SKIP] No catch-up rows left to mark. {_summary(groups)}")
            return 0

        problem = nullable_problem(engine)
        if problem:
            logger.error(f"[FAIL] {TABLE}.{problem} cannot hold NULL; nothing changed")
            return 1

        export_path = export_rows(path, groups["to_mark"])
        logger.info(f"Saved the {len(groups['to_mark'])} rows to change to {export_path}")
        changed = mark_not_recorded(engine, groups["to_mark"])
        after = classify(load_rows(engine))
        logger.info(f"[OK] Marked {changed} catch-up row(s) as not recorded. {_summary(after)}")
        return 0
    except Exception:
        logger.exception("[FAIL] Could not update the sandbox daily P&L history")
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
