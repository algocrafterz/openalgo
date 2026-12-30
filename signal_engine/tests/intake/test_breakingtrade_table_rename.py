"""Table rename in data/breakingtrade.db: snapshots -> poll_data, alerts -> outbox.

The migration runs on the first connection of the poller (store._connect, alerts._connect) and of
the engine's outbox drain (ingest_outbox.signal_table_missing / prepare), BEFORE any schema
script, so an empty new table is never created over the old data. Every test works on a temp
file; the real database is never opened.
"""

from __future__ import annotations

import importlib.util
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

from signal_engine.intake import breakingtrade_tables, ingest_outbox
from signal_engine.analysis.breakingtrade import alerts, maintenance, store

# The live schema before the rename (copied from sqlite_master of the real file, read-only).
_LEGACY_DDL = """
CREATE TABLE snapshots (
    captured_at TEXT NOT NULL,
    kind        TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    sector TEXT, price TEXT, change_pct TEXT, ib_pct TEXT, opening TEXT, open_type TEXT,
    open_type_dir TEXT, tail TEXT, single_print TEXT, poor_hl TEXT, day_type TEXT,
    day_type_dir TEXT, tpo_pos TEXT, tpo_pos_count TEXT, tpo_pos_prev TEXT, surge_x TEXT,
    delivery_pct TEXT,
    payload     TEXT NOT NULL,
    PRIMARY KEY (captured_at, kind, symbol)
);
CREATE INDEX idx_snapshots_symbol ON snapshots (symbol, captured_at);
CREATE INDEX idx_snapshots_daytype ON snapshots (day_type, captured_at);
CREATE TABLE scan_hits (
    captured_at TEXT NOT NULL, scan TEXT NOT NULL, direction TEXT NOT NULL,
    symbol TEXT NOT NULL, is_new INTEGER NOT NULL, PRIMARY KEY (captured_at, scan, symbol)
);
CREATE INDEX idx_scan_hits_new ON scan_hits (is_new, captured_at);
CREATE TABLE alerts (
    created_at  TEXT NOT NULL,
    kind        TEXT NOT NULL,
    symbol      TEXT,
    direction   TEXT,
    scan        TEXT,
    message     TEXT NOT NULL,
    delivered   INTEGER NOT NULL DEFAULT 0
, message_id INTEGER, strategy TEXT, range_integrity INTEGER, entry_vs_ib REAL,
  engine_status TEXT, engine_channel TEXT, engine_dedupe_key TEXT, engine_sig_id TEXT,
  engine_claimed_at TEXT, engine_consumed_at TEXT, engine_attempts INTEGER DEFAULT 0,
  engine_note TEXT, engine_owner TEXT, engine_resolved_at TEXT, engine_resolved_note TEXT);
CREATE INDEX idx_alerts_created ON alerts (created_at);
CREATE INDEX idx_alerts_symbol ON alerts (symbol, created_at);
CREATE UNIQUE INDEX idx_alerts_engine_dedupe ON alerts (engine_dedupe_key)
    WHERE engine_dedupe_key IS NOT NULL
    AND engine_status IN ('pending', 'claimed', 'consumed', 'unconfirmed');
CREATE INDEX idx_alerts_engine_open ON alerts (engine_status)
    WHERE engine_status IN ('pending', 'claimed');
CREATE TABLE outbox_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO outbox_meta VALUES ('cutover_at', '2026-11-01 09:00:00');
"""

_NEW_INDEXES = {
    "idx_poll_data_symbol",
    "idx_poll_data_daytype",
    "idx_outbox_created",
    "idx_outbox_symbol",
    "idx_outbox_engine_dedupe",
    "idx_outbox_engine_open",
}
_OLD_INDEXES = {
    "idx_snapshots_symbol",
    "idx_snapshots_daytype",
    "idx_alerts_created",
    "idx_alerts_symbol",
    "idx_alerts_engine_dedupe",
    "idx_alerts_engine_open",
}


def _legacy_db(path, snapshots: int = 30, alert_rows: int = 12) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(_LEGACY_DDL)
        conn.executemany(
            "INSERT INTO snapshots (captured_at, kind, symbol, day_type, payload) "
            "VALUES (?, 'market_profile', ?, 'Trend', '{}')",
            [(f"2026-12-29 09:{i % 60:02d}:00", f"SYM{i}") for i in range(snapshots)],
        )
        conn.executemany(
            "INSERT INTO scan_hits VALUES (?, 'scan', 'up', ?, 1)",
            [("2026-12-29 09:30:00", f"SYM{i}") for i in range(5)],
        )
        conn.executemany(
            "INSERT INTO alerts (created_at, kind, symbol, strategy, message, delivered, "
            "engine_status, engine_dedupe_key, engine_sig_id, engine_attempts) "
            "VALUES (?, 'trade_signal', ?, 'BREAKINGTRADE', 'm', 0, ?, ?, ?, 1)",
            [
                (
                    f"2026-12-29 10:{i:02d}:00",
                    f"SYM{i}",
                    "consumed" if i % 2 else "unconfirmed",
                    f"key{i}",
                    f"BTO{i}",
                )
                for i in range(alert_rows)
            ],
        )
        conn.commit()


def _tables(path) -> set:
    with closing(sqlite3.connect(path)) as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _indexes(path) -> set:
    with closing(sqlite3.connect(path)) as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}


def _count(path, table) -> int:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "breakingtrade.db")
    monkeypatch.setattr(store, "_DB_PATH", path)
    monkeypatch.setattr(ingest_outbox, "DB_PATH", path)
    return path


def test_store_connect_renames_legacy_tables_with_rows_indexes_and_engine_columns(db):
    _legacy_db(db)
    engine_before = None
    with closing(sqlite3.connect(db)) as conn:
        engine_before = conn.execute(
            "SELECT rowid, engine_status, engine_dedupe_key, engine_sig_id, engine_attempts "
            "FROM alerts ORDER BY rowid"
        ).fetchall()

    store._connect().close()

    tables = _tables(db)
    assert {"poll_data", "outbox", "scan_hits", "outbox_meta"} <= tables
    assert not {"snapshots", "alerts"} & tables
    assert _count(db, "poll_data") == 30
    assert _count(db, "outbox") == 12
    assert _count(db, "scan_hits") == 5
    assert _count(db, "outbox_meta") == 1
    indexes = _indexes(db)
    assert _NEW_INDEXES <= indexes
    assert not _OLD_INDEXES & indexes
    assert "sqlite_autoindex_poll_data_1" in indexes
    assert "idx_scan_hits_new" in indexes
    with closing(sqlite3.connect(db)) as conn:
        after = conn.execute(
            "SELECT rowid, engine_status, engine_dedupe_key, engine_sig_id, engine_attempts "
            "FROM outbox ORDER BY rowid"
        ).fetchall()
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        # The renamed unique partial index still enforces the dedupe contract.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO outbox (created_at, kind, message, engine_status, engine_dedupe_key)"
                " VALUES ('2026-12-29 11:00:00', 'trade_signal', 'm', 'pending', 'key1')"
            )
    assert after == engine_before


def test_alerts_connect_migrates_before_its_schema_runs(db):
    _legacy_db(db)
    with closing(alerts._connect()):
        pass
    assert "alerts" not in _tables(db)
    assert _count(db, "outbox") == 12
    assert _count(db, "poll_data") == 30


def test_second_run_is_a_no_op(db):
    _legacy_db(db)
    with closing(sqlite3.connect(db)) as conn:
        first = breakingtrade_tables.migrate(conn)
    with closing(sqlite3.connect(db)) as conn:
        second = breakingtrade_tables.migrate(conn)
    assert first["renamed"] == ["snapshots->poll_data", "alerts->outbox"]
    assert second == {"renamed": [], "dropped_empty": [], "indexes": []}
    assert _count(db, "poll_data") == 30
    assert _count(db, "outbox") == 12


def test_empty_new_table_is_dropped_and_old_one_renamed(db):
    _legacy_db(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE outbox (created_at TEXT, kind TEXT, message TEXT)")
        conn.execute("CREATE INDEX idx_outbox_created ON outbox (created_at)")
        conn.commit()
        result = breakingtrade_tables.migrate(conn)
    assert "outbox" in result["dropped_empty"]
    assert _count(db, "outbox") == 12
    with closing(sqlite3.connect(db)) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(outbox)")}
    assert "engine_status" in cols
    assert "alerts" not in _tables(db)


def test_empty_old_table_beside_a_populated_new_one_is_dropped(db):
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE alerts (created_at TEXT, kind TEXT, message TEXT)")
        conn.execute("CREATE INDEX idx_alerts_created ON alerts (created_at)")
        conn.execute("CREATE TABLE outbox (created_at TEXT, kind TEXT, message TEXT)")
        conn.execute("INSERT INTO outbox VALUES ('2026-12-29', 'health', 'x')")
        conn.commit()
        result = breakingtrade_tables.migrate(conn)
    assert "alerts" in result["dropped_empty"]
    assert "alerts" not in _tables(db)
    assert "idx_alerts_created" not in _indexes(db)
    assert _count(db, "outbox") == 1


def test_both_tables_with_rows_raise_and_change_nothing(db):
    _legacy_db(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE outbox (created_at TEXT, kind TEXT, message TEXT)")
        conn.execute("INSERT INTO outbox VALUES ('2026-12-29', 'health', 'x')")
        conn.commit()
        schema_before = conn.execute("SELECT * FROM sqlite_master ORDER BY name").fetchall()
        with pytest.raises(breakingtrade_tables.TableRenameConflict, match="alerts.*outbox"):
            breakingtrade_tables.migrate(conn)
        assert conn.execute("SELECT * FROM sqlite_master ORDER BY name").fetchall() == (
            schema_before
        )
    # snapshots was renamable but nothing changed: the check covers every pair first.
    assert {"snapshots", "alerts", "outbox"} <= _tables(db)
    assert "poll_data" not in _tables(db)
    assert _count(db, "alerts") == 12


def test_store_connect_refuses_to_run_on_a_conflict(db):
    _legacy_db(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE poll_data (captured_at TEXT, kind TEXT, symbol TEXT)")
        conn.execute("INSERT INTO poll_data VALUES ('x', 'y', 'z')")
        conn.commit()
    with pytest.raises(breakingtrade_tables.TableRenameConflict):
        store._connect()


def test_fresh_database_gets_only_new_names(db):
    store._connect().close()
    with closing(alerts._connect()):
        pass
    ingest_outbox.prepare()
    tables = _tables(db)
    assert {"poll_data", "outbox", "scan_hits", "outbox_meta"} <= tables
    assert not {"snapshots", "alerts"} & tables
    indexes = _indexes(db)
    assert _NEW_INDEXES <= indexes
    assert not _OLD_INDEXES & indexes


_BTST_TABLES = {"btst_candidates", "paper_trades"}


def test_fresh_database_never_gets_the_removed_btst_tables(db):
    store._connect().close()
    with closing(alerts._connect()):
        pass
    ingest_outbox.prepare()
    assert not _BTST_TABLES & _tables(db)
    assert not {i for i in _indexes(db) if "btst" in i or "paper" in i}


def test_old_btst_tables_in_an_unmigrated_file_are_ignored_and_untouched(db):
    _legacy_db(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript(
            "CREATE TABLE btst_candidates (trade_day TEXT, mode TEXT, symbol TEXT, "
            "delivery_pct REAL, change_pct REAL, rank INTEGER, recorded_at TEXT);"
            "CREATE INDEX idx_btst_candidates_day ON btst_candidates (trade_day, mode);"
            "CREATE TABLE paper_trades (strategy TEXT, symbol TEXT, entry_at TEXT, "
            "entry_price REAL, status TEXT);"
            "INSERT INTO btst_candidates VALUES ('2026-11-02','live','AAA',0.5,1.0,0,'x');"
            "INSERT INTO paper_trades VALUES ('BTST','AAA','2026-11-02 14:50',10.0,'closed');"
        )
        conn.commit()
    store._connect().close()
    with closing(alerts._connect()):
        pass
    ingest_outbox.prepare()
    assert {"poll_data", "outbox"} <= _tables(db)
    assert not {"snapshots", "alerts"} & _tables(db)
    assert _BTST_TABLES <= _tables(db)
    assert _count(db, "btst_candidates") == 1
    assert _count(db, "paper_trades") == 1


def test_engine_drain_sees_a_legacy_table_and_migrates_it(db):
    _legacy_db(db)
    assert ingest_outbox.signal_table_missing() is None
    assert "alerts" in _tables(db)  # the read-only check changes nothing
    ingest_outbox.prepare()
    assert {"poll_data", "outbox"} <= _tables(db)
    assert not {"snapshots", "alerts"} & _tables(db)
    assert ingest_outbox.fetch_pending() == []
    assert len(ingest_outbox.fetch_unconfirmed()) == 6


def test_missing_table_is_still_reported_for_a_db_without_either_name(db):
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE unrelated (x)")
    assert ingest_outbox.signal_table_missing() == "the outbox table does not exist"


def test_concurrent_poller_and_engine_start_migrate_once(db):
    _legacy_db(db, snapshots=3000, alert_rows=40)
    start = threading.Barrier(6)
    errors: list = []

    def poller():
        try:
            start.wait()
            store._connect().close()
            with closing(alerts._connect()):
                pass
        except Exception as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(exc)

    def engine():
        try:
            start.wait()
            ingest_outbox.prepare()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=poller) for _ in range(3)]
    threads += [threading.Thread(target=engine) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert errors == []
    assert not {"snapshots", "alerts"} & _tables(db)
    assert _count(db, "poll_data") == 3000
    assert _count(db, "outbox") == 40
    assert _NEW_INDEXES <= _indexes(db)


def test_migrate_waits_for_a_writer_instead_of_failing(db):
    _legacy_db(db)
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    released = threading.Timer(0.5, lambda: holder.execute("COMMIT"))
    released.start()
    try:
        # A plain connection: OpenAlgo's database package (imported by other tests) wraps
        # sqlite3.connect with its own lock retry, which would hide a missing retry here.
        with closing(sqlite3.connect(db, timeout=0.05, factory=sqlite3.Connection)) as conn:
            result = breakingtrade_tables.migrate(conn, wait_seconds=10)
    finally:
        released.join()
        holder.close()
    assert result["renamed"] == ["snapshots->poll_data", "alerts->outbox"]


def test_maintenance_prune_runs_on_the_new_name(db):
    _legacy_db(db)
    deleted = maintenance.prune_database(db, retention_days=1)
    assert "poll_data" in deleted
    assert "snapshots" not in _tables(db)


def _upgrade_script():
    path = Path(__file__).resolve().parents[3] / "upgrade" / "migrate_breakingtrade_outbox.py"
    spec = importlib.util.spec_from_file_location("migrate_breakingtrade_outbox_rename", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_upgrade_script_status_reports_the_pending_rename_and_apply_does_it(db, capsys):
    _legacy_db(db)
    script = _upgrade_script()
    assert script.run(db, status_only=True) == 0
    assert "table rename pending (snapshots, alerts)" in capsys.readouterr().out
    assert "alerts" in _tables(db)
    assert script.run(db) == 0
    out = capsys.readouterr().out
    assert "snapshots->poll_data" in out and "alerts->outbox" in out
    assert not {"snapshots", "alerts"} & _tables(db)
    assert _count(db, "outbox") == 12


def test_unconfirmed_check_reads_a_not_yet_renamed_file(db):
    """A read-only check run before the first start after the deploy must still see the rows."""
    _legacy_db(db)
    assert len(ingest_outbox.fetch_unconfirmed()) == 6
    assert "alerts" in _tables(db)


_CHILD = """
import sqlite3, sys, time
sys.path.insert(0, {repo!r})
from signal_engine.intake import ingest_outbox
from signal_engine.analysis.breakingtrade import alerts, store
store._DB_PATH = ingest_outbox.DB_PATH = {db!r}
time.sleep(max(0.0, {start!r} - time.time()))
if {role!r} == "poller":
    store._connect().close()
    alerts._connect().close()
else:
    ingest_outbox.prepare()
print("ok", "database" in sys.modules)
"""


def test_separate_poller_and_engine_processes_starting_together(db):
    """Real processes (no in-process lock wrapper): both roles start at the same instant."""
    _legacy_db(db, snapshots=20000, alert_rows=50)
    repo = str(Path(__file__).resolve().parents[3])
    start = time.time() + 3.0
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _CHILD.format(repo=repo, db=db, start=start, role=role)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for role in ("poller", "engine", "poller", "engine")
    ]
    results = [p.communicate(timeout=120) for p in procs]
    for proc, (out, err) in zip(procs, results, strict=True):
        assert proc.returncode == 0, err[-2000:]
        assert out.startswith("ok")
    assert not {"snapshots", "alerts"} & _tables(db)
    assert _count(db, "poll_data") == 20000
    assert _count(db, "outbox") == 50
    assert _NEW_INDEXES <= _indexes(db)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
