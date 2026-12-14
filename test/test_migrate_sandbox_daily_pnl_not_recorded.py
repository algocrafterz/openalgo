"""The catch-up sandbox daily P&L rows are marked not recorded, and nothing else moves.

``upgrade/migrate_sandbox_daily_pnl_not_recorded.py`` runs against a database
built with the schema as it shipped, before and after the charges column,
holding rows copied from a real sandbox database: the 23:59 IST job's rows and
the startup catch-up's rows, which stored the all-time cumulative realized P&L
as the day's.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "upgrade" / "migrate_sandbox_daily_pnl_not_recorded.py"

SCHEMA_WITHOUT_CHARGES = """
CREATE TABLE sandbox_daily_pnl (
    id INTEGER NOT NULL,
    user_id VARCHAR(50) NOT NULL,
    date DATE NOT NULL,
    realized_pnl DECIMAL(15, 2),
    positions_unrealized_pnl DECIMAL(15, 2),
    holdings_unrealized_pnl DECIMAL(15, 2),
    total_mtm DECIMAL(15, 2),
    available_balance DECIMAL(15, 2),
    used_margin DECIMAL(15, 2),
    portfolio_value DECIMAL(15, 2),
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT unique_user_daily_pnl UNIQUE (user_id, date)
)
"""

#: (id, date, realized, positions unrealized, holdings unrealized, total mtm,
#: charges, portfolio value, created_at UTC), copied from a real sandbox.db.
CRON_ROWS = [
    (1, "2026-03-08", 0, 0, 0, 0, 0, 100000, "2026-03-08 18:29:00"),
    (85, "2026-11-25", 19407.72, 0, -1472.98, 17934.74, 0, 9955692.97, "2026-11-25 18:29:03"),
    (89, "2026-12-01", -6945.25, 0, -849.76, -7795.01, 0, 9955166.16, "2026-12-01 18:29:00"),
    (94, "2026-12-09", 8705.64, 0, -40.42, 8665.22, 7117.68, 9943436.13, "2026-12-09 18:29:00"),
]
CATCH_UP_ROWS = [
    (8, "2026-03-17", 25.5, 0, 0, 25.5, 0, 100025.5, "2026-03-17 18:55:20"),
    (42, "2026-09-15", -1127.04, 0, 0, -1127.04, 0, 9998872.96, "2026-09-16 10:00:46"),
    (92, "2026-12-07", -59077.05, 0, 0, -59077.05, 0, 9941039.95, "2026-12-07 19:37:35"),
    (93, "2026-12-08", -57356.88, 0, 0, -57356.88, 911.95, 9941848.17, "2026-12-09 03:00:36"),
    (95, "2026-12-10", -48374.04, 0, 0, -48374.04, 2924.82, 9925730.39, "2026-12-11 03:00:40"),
    (96, "2026-12-11", -48884.44, 0, 0, -48884.44, 6585.11, 9933692.99, "2026-12-12 14:58:25"),
]
#: A 23:59 job that fired late, inside its 300 s misfire grace, and a row that
#: is neither shape (unrealized P&L recorded outside the job's window).
LATE_CRON_ROW = (200, "2026-12-14", 120.0, 0, 0, 120.0, 10.0, 1000.0, "2026-12-14 18:33:10")
OTHER_ROW = (201, "2026-12-15", 50.0, 0, -5.0, 45.0, 1.0, 1000.0, "2026-12-16 03:00:00")

FOUR = ("realized_pnl", "positions_unrealized_pnl", "holdings_unrealized_pnl", "total_mtm")


def _build(path: Path, with_charges: bool) -> None:
    conn = sqlite3.connect(path)
    conn.execute(SCHEMA_WITHOUT_CHARGES)
    if with_charges:
        conn.execute("ALTER TABLE sandbox_daily_pnl ADD COLUMN charges DECIMAL(15, 2) DEFAULT 0.00")
    for row in [*CRON_ROWS, *CATCH_UP_ROWS, LATE_CRON_ROW, OTHER_ROW]:
        rid, day, realized, pos, hold, mtm, charges, value, created = row
        columns = (
            "id, user_id, date, realized_pnl, positions_unrealized_pnl, holdings_unrealized_pnl,"
            " total_mtm, available_balance, used_margin, portfolio_value, created_at"
        )
        values = [rid, "trader", day, realized, pos, hold, mtm, value, 0, value, created]
        if with_charges:
            columns += ", charges"
            values.append(charges)
        marks = ", ".join("?" for _ in values)
        conn.execute(f"INSERT INTO sandbox_daily_pnl ({columns}) VALUES ({marks})", values)
    conn.commit()
    conn.close()


def _rows(path: Path) -> dict:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = {row["id"]: dict(row) for row in conn.execute("SELECT * FROM sandbox_daily_pnl")}
    conn.close()
    return rows


def _run(path: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, SANDBOX_DATABASE_URL=f"sqlite:///{path}")
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=ROOT / "upgrade",
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.fixture(params=[True, False], ids=["with_charges_column", "before_charges_column"])
def database(request, tmp_path):
    path = tmp_path / "sandbox.db"
    _build(path, with_charges=request.param)
    return path


def test_status_changes_nothing_and_names_the_catch_up_rows(database):
    before = _rows(database)

    result = _run(database, "--status")

    assert result.returncode == 0, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert "catch-up rows to mark 6" in output
    assert "23:59 rows 5" in output
    assert "other rows left alone 1" in output
    assert _rows(database) == before


def test_marks_only_catch_up_rows_and_a_second_run_changes_nothing(database):
    before = _rows(database)

    first = _run(database)
    assert first.returncode == 0, first.stdout + first.stderr
    after = _rows(database)

    catch_up_ids = {row[0] for row in CATCH_UP_ROWS}
    for rid, row in before.items():
        if rid in catch_up_ids:
            for key, value in row.items():
                expected = None if key in FOUR else value
                assert after[rid][key] == expected, (rid, key)
        else:
            assert after[rid] == row, rid

    second = _run(database)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "catch-up rows to mark 0" in second.stdout + second.stderr
    assert _rows(database) == after

    status = _run(database, "--status")
    assert "Nothing to change." in status.stdout + status.stderr

    # Rows go to NULL, not away, and no missing day is added.
    assert len(after) == len(before)

    exports = list(database.parent.glob("sandbox_daily_pnl_catch_up_rows-*.json"))
    assert len(exports) == 1
    saved = json.loads(exports[0].read_text(encoding="utf-8"))["rows"]
    assert sorted(row["id"] for row in saved) == sorted(catch_up_ids)
    assert {row["id"]: row["realized_pnl"] for row in saved}[96] == -48884.44


def test_a_row_edited_after_the_check_is_not_overwritten(tmp_path):
    sys.path.insert(0, str(ROOT / "upgrade"))
    try:
        import migrate_sandbox_daily_pnl_not_recorded as migration
    finally:
        sys.path.remove(str(ROOT / "upgrade"))
    from sqlalchemy import create_engine

    path = tmp_path / "sandbox.db"
    _build(path, with_charges=True)
    engine = create_engine(f"sqlite:///{path}")
    try:
        groups = migration.classify(migration.load_rows(engine))
        conn = sqlite3.connect(path)
        conn.execute("UPDATE sandbox_daily_pnl SET realized_pnl = 16431.28 WHERE id = 96")
        conn.commit()
        conn.close()
        changed = migration.mark_not_recorded(engine, groups["to_mark"])
    finally:
        engine.dispose()

    assert changed == len(CATCH_UP_ROWS) - 1
    assert _rows(path)[96]["realized_pnl"] == 16431.28


def test_a_missing_database_is_left_alone(tmp_path):
    path = tmp_path / "absent.db"

    result = _run(path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not path.exists()
