"""Close-day and open-day visibility of unresolved 'unconfirmed' BreakingTrade exits."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from signal_engine.intake import ingest_outbox
from signal_engine.analysis.breakingtrade import alerts, store, tp_watch
from signal_engine.ops import exits, logscan, readiness
from signal_engine.ops import model as ops_model
from signal_engine.ops.__main__ import main as ops_main

FULL = "BREAKINGTRADE EXIT\nSymbol: TCS\nEntry: 0.0\nSL: 0.0\nTP: 1.0\nTPLevel: {lvl}\nExitQtyPct: {pct}"


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "breakingtrade.db")
    monkeypatch.setattr(ingest_outbox, "DB_PATH", path)
    monkeypatch.setattr(store, "_DB_PATH", path)
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(alerts._SCHEMA)
        alerts._add_missing_columns(conn)
        ingest_outbox.ensure_schema(conn, now=datetime.now(UTC) - timedelta(days=2))
        conn.commit()
    return path


def _add(
    path,
    *,
    status="unconfirmed",
    symbol="TCS",
    strategy="BREAKINGTRADE",
    level="TP2",
    pct=100.0,
    note="failed at or after the order step, not resent | tracked_position=100 LONG",
    created="2026-12-01 10:30:00",
):
    with closing(sqlite3.connect(path)) as conn:
        cur = conn.execute(
            "INSERT INTO outbox (created_at, kind, symbol, strategy, message, delivered, scan, "
            "engine_status, engine_sig_id, engine_attempts, engine_claimed_at, engine_note) "
            "VALUES (?, 'tp_hit', ?, ?, ?, 0, ?, ?, ?, 1, ?, ?)",
            (
                created,
                symbol,
                strategy,
                FULL.format(lvl=level, pct=pct).replace("TCS", symbol),
                level,
                status,
                f"sig-{symbol}-{level}",
                created,
                note,
            ),
        )
        conn.commit()
        assert cur.lastrowid is not None
        return cur.lastrowid


def _digest(path) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def test_no_unconfirmed_rows_is_ok_and_says_so(db_path):
    _add(db_path, status="consumed")
    result, found = exits.check()
    assert result.status == ops_model.OK and found == []
    assert "none unresolved" in exits.render(found, "2026-12-01")


def test_a_missing_database_is_ok_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest_outbox, "DB_PATH", str(tmp_path / "absent.db"))
    result, found = exits.check()
    assert result.status == ops_model.OK and found == []


def test_several_unconfirmed_rows_fail_and_each_row_is_listed(db_path):
    a = _add(db_path, symbol="TCS", level="TP2")
    b = _add(db_path, symbol="INFY", level="TP1", pct=50.0, strategy="BREAKINGTRADE-RI")
    result, found = exits.check()
    assert result.status == ops_model.FAIL
    assert [r["id"] for r in found] == [a, b]
    assert f"row {a}" in result.evidence and f"row {b}" in result.evidence
    assert "2 unresolved" in result.evidence
    text = exits.render(found, "2026-12-01")
    assert text.startswith("# ACTION REQUIRED, 2026-12-01: 2 unconfirmed exit(s)")
    for field in (
        "Strategy: BREAKINGTRADE-RI",
        "Symbol: INFY",
        "Tracked position when it was recorded: 100 LONG",
        "Signal id: sig-INFY-TP1",
        "Level: TP1",
        "Kind: tp_hit",
        f"Row id: {b}",
        "Attempts: 1",
        "Reason: failed at or after the order step, not resent",
        "Created: 2026-12-01 10:30:00",
        "Claimed: 2026-12-01 10:30:00",
        "Check the broker position for BREAKINGTRADE-RI INFY",
        f"--resolve {b} --symbol INFY --note",
    ):
        assert field in text, field


def test_the_text_says_square_off_is_not_proof_and_uses_trader_words(db_path):
    _add(db_path)
    _, found = exits.check()
    text = exits.render(found, "2026-12-01") + exits.headline(found)
    assert "MIS auto-square-off at the close is not proof that the exit was resolved" in text
    assert not re.search(r"\barm(ed|ing)?\b|paper trading|http|traceback", text, re.I)


def test_a_partial_exit_is_marked_partial(db_path):
    _add(db_path, level="TP1", pct=50.0)
    result, found = exits.check()
    assert found[0]["partial"] is True
    assert "PARTIAL" in result.evidence
    assert "(1 partial)" in exits.headline(found)
    assert "PARTIAL EXIT" in exits.render(found, "2026-12-01")


def test_an_older_unresolved_row_still_counts(db_path):
    _add(db_path, created="2026-11-20 10:30:00")
    _, found = exits.check()
    assert len(found) == 1 and found[0]["created"].startswith("2026-11-20")


def test_a_resolved_row_is_excluded_and_keeps_its_status(db_path):
    a = _add(db_path, symbol="TCS")
    b = _add(db_path, symbol="INFY")
    assert ingest_outbox.resolve_unconfirmed(a, "checked the broker, flat") is True
    _, found = exits.check()
    assert [r["id"] for r in found] == [b]
    with closing(sqlite3.connect(db_path)) as conn:
        status, at, note = conn.execute(
            "SELECT engine_status, engine_resolved_at, engine_resolved_note FROM outbox "
            "WHERE rowid = ?",
            (a,),
        ).fetchone()
    assert status == "unconfirmed" and at and note == "checked the broker, flat"
    # resolving twice, or resolving a row that is not unconfirmed, changes nothing
    assert ingest_outbox.resolve_unconfirmed(a, "again") is False
    done = _add(db_path, status="consumed")
    assert ingest_outbox.resolve_unconfirmed(done, "no") is False


def test_a_resolved_row_is_still_counted_as_sent_by_tp_watch(db_path):
    rid = _add(db_path, level="TP2", created="2026-12-01 10:30:00")
    ingest_outbox.resolve_unconfirmed(rid, "done by hand")
    assert tp_watch._last_level_hit("TCS", "2026-01-01 00:00:00", "BREAKINGTRADE") == "TP2"


def test_resolve_cli_needs_a_note_and_sends_nothing(db_path, capsys):
    rid = _add(db_path)
    sym = ["--symbol", "tcs"]
    with pytest.raises(SystemExit):
        ingest_outbox.main(["--resolve", str(rid), *sym, "--note", "  "])
    assert ingest_outbox.main(["--resolve", str(rid), *sym, "--note", "flat at broker"]) == 0
    assert exits.check()[1] == []
    assert ingest_outbox.main(["--resolve", str(rid), *sym, "--note", "again"]) == 1
    out = capsys.readouterr().out
    assert "Nothing was sent" in out and "was not changed" in out


def test_resolve_cli_needs_the_symbol_and_refuses_a_different_one(db_path, capsys):
    rid = _add(db_path, symbol="TCS")
    with pytest.raises(SystemExit):
        ingest_outbox.main(["--resolve", str(rid), "--note", "x"])
    before = _digest(db_path)
    assert ingest_outbox.main(["--resolve", str(rid), "--symbol", "INFY", "--note", "x"]) == 1
    out = capsys.readouterr().out
    assert "was not changed" in out and "TCS" in out and "INFY" in out
    assert _digest(db_path) == before
    assert len(exits.check()[1]) == 1


def test_the_check_reads_without_writing(db_path):
    _add(db_path)
    _add(db_path, symbol="INFY")
    before = _digest(db_path)
    exits.check()
    exits.rows()
    assert _digest(db_path) == before
    with (
        closing(ingest_outbox._open(db_path, read_only=True)) as conn,
        pytest.raises(sqlite3.OperationalError),
    ):
        conn.execute("UPDATE outbox SET engine_status = 'pending'")


def test_a_database_from_before_the_resolved_columns_still_lists_its_rows(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    monkeypatch.setattr(ingest_outbox, "DB_PATH", path)
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(alerts._SCHEMA)
        alerts._add_missing_columns(conn)
        ingest_outbox.ensure_schema(conn, now=datetime.now(UTC) - timedelta(days=2))
        conn.execute("ALTER TABLE outbox DROP COLUMN engine_resolved_note")
        conn.execute("ALTER TABLE outbox DROP COLUMN engine_resolved_at")
        conn.commit()
    _add(path)
    before = _digest(path)
    _, found = exits.check()
    assert len(found) == 1 and _digest(path) == before


def test_an_unreadable_database_is_a_fail_never_ok(tmp_path, monkeypatch):
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"this is not a database" * 50)
    monkeypatch.setattr(ingest_outbox, "DB_PATH", str(bad))
    result, found = exits.check()
    assert result.status == ops_model.FAIL and found == []
    assert "cannot be ruled out" in result.evidence and "by hand" in result.evidence


def test_a_locked_database_is_a_fail(db_path, monkeypatch):
    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ingest_outbox, "_RETRY_SLEEP", 0)
    monkeypatch.setattr(ingest_outbox, "_open", locked)
    result, found = exits.check()
    assert result.status == ops_model.FAIL and found == []
    assert "cannot be ruled out" in result.evidence


def test_nothing_to_read_is_ok_but_says_which_case(tmp_path, monkeypatch):
    missing = str(tmp_path / "none.db")
    result, _ = exits.check(missing)
    assert result.status == ops_model.OK and "no outbox database found" in result.evidence

    empty = str(tmp_path / "empty.db")
    sqlite3.connect(empty).close()
    result, _ = exits.check(empty)
    assert result.status == ops_model.OK and "not migrated yet" in result.evidence
    assert "no outbox table" in result.evidence

    old = str(tmp_path / "old.db")
    with closing(sqlite3.connect(old)) as conn:
        conn.execute("CREATE TABLE outbox (id INTEGER PRIMARY KEY, symbol TEXT)")
        conn.commit()
    result, _ = exits.check(old)
    assert result.status == ops_model.OK and "no engine_status column" in result.evidence


def test_the_marker_is_defined_once():
    assert exits._HELD is ingest_outbox.TRACKED_MARKER


def test_write_report_resolves_reports_at_call_time(tmp_path, monkeypatch):
    monkeypatch.setattr(ops_model, "REPORTS", str(tmp_path))
    result = ops_model.Check(exits.CHECK_NAME, ops_model.OK, "x")
    exits.write_report("2026-12-01", result, [])
    assert (tmp_path / "unconfirmed-exits-2026-12-01.md").exists()


def test_an_unreadable_outbox_turns_the_logs_step_red_and_track_records_it(tmp_path, monkeypatch):
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"this is not a database" * 50)
    monkeypatch.setattr(ingest_outbox, "DB_PATH", str(bad))
    result = _logs_run(monkeypatch, tmp_path)
    assert result["verdict"] == "RED"
    assert result["checks"][0]["status"] == "FAIL"
    assert "cannot be ruled out" in result["checks"][0]["evidence"]
    from blueprints.ops_findings import enumerate_findings

    failed = [
        f
        for f in enumerate_findings("2026-12-01", str(tmp_path))
        if f["status"] == "FAIL" and f["name"] == exits.CHECK_NAME
    ]
    assert len(failed) == 1
    text = (tmp_path / "unconfirmed-exits-2026-12-01.md").read_text(encoding="utf-8")
    assert "NOT CHECKED" in text and "none unresolved" not in text


def _logs_run(monkeypatch, tmp_path, day="2026-12-01"):
    """logscan.run with no error records, writing into a temp folder."""
    from collections import Counter

    monkeypatch.setattr(logscan, "_counts", lambda d: (Counter(), {}))
    monkeypatch.setattr(logscan, "_sessions_before", lambda d, n: [])
    write_phase = logscan.write_phase
    write_report = exits.write_report
    monkeypatch.setattr(
        logscan, "write_phase", lambda *a, **k: write_phase(*a, folder=str(tmp_path), **k)
    )
    monkeypatch.setattr(
        exits,
        "write_report",
        lambda day_, res, found, folder=None: write_report(day_, res, found, str(tmp_path)),
    )
    logscan.run(day)
    return ops_model.read_phase("logs", day, folder=str(tmp_path))


def test_the_close_day_logs_step_is_red_with_the_headline_first(db_path, tmp_path, monkeypatch):
    _add(db_path)
    result = _logs_run(monkeypatch, tmp_path)
    assert result["verdict"] == "RED"
    assert result["checks"][0]["name"] == "unconfirmed exits"
    assert result["checks"][0]["status"] == "FAIL"
    md = (tmp_path / "logs-2026-12-01.md").read_text(encoding="utf-8")
    assert "ACTION REQUIRED: 1 exit not confirmed" in md.split("## Details")[0]
    assert "not proof that the exit was resolved" in md
    report = (tmp_path / "unconfirmed-exits-2026-12-01.md").read_text(encoding="utf-8")
    assert report.startswith("# ACTION REQUIRED")


def test_the_close_day_logs_step_is_not_red_when_nothing_is_unresolved(
    db_path, tmp_path, monkeypatch
):
    a = _add(db_path)
    ingest_outbox.resolve_unconfirmed(a, "closed by hand")
    result = _logs_run(monkeypatch, tmp_path)
    assert result["verdict"] == "GREEN"
    assert "ACTION REQUIRED" not in (tmp_path / "logs-2026-12-01.md").read_text(encoding="utf-8")


def test_the_ops_exits_command_exits_1_only_when_something_is_unresolved(
    db_path, tmp_path, monkeypatch, capsys
):
    write_report = exits.write_report
    monkeypatch.setattr(
        exits,
        "write_report",
        lambda day_, res, found, folder=None: write_report(day_, res, found, str(tmp_path)),
    )
    assert ops_main(["exits", "--day", "2026-12-01"]) == 0
    _add(db_path)
    assert ops_main(["exits", "--day", "2026-12-01"]) == 1
    assert "ACTION REQUIRED" in capsys.readouterr().out


def test_open_day_readiness_includes_the_unconfirmed_exits_check(db_path, monkeypatch):
    ok = ops_model.Check("x", ops_model.OK, "fine")
    for name in (
        "_services",
        "_health",
        "_engine_startup",
        "_poller_started",
        "_clock",
        "_late_wake",
        "_overnight_errors",
        "_yesterday_close",
        "_calendar_coverage",
    ):
        monkeypatch.setattr(readiness, name, lambda *a, **k: ok)
    monkeypatch.setattr(readiness, "_price_history", lambda *a, **k: ok)
    for name in ("_broker_and_mode", "_ports", "_disk_and_databases", "_morning_tasks"):
        monkeypatch.setattr(readiness, name, lambda *a, **k: [])
    seen = {}
    monkeypatch.setattr(
        readiness, "write_phase", lambda phase, day, checks, summary: seen.update(c=checks)
    )
    _add(db_path)
    readiness.open_day("2026-12-01")
    mine = [c for c in seen["c"] if c.name == "unconfirmed exits"]
    assert len(mine) == 1 and mine[0].status == ops_model.FAIL


def test_the_migration_adds_the_resolved_columns_idempotently(tmp_path, capsys):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "migrate_bt_outbox",
        Path(__file__).resolve().parents[3] / "upgrade" / "migrate_breakingtrade_outbox.py",
    )
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    path = str(tmp_path / "old.db")
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(alerts._SCHEMA)
        alerts._add_missing_columns(conn)
        ingest_outbox.ensure_schema(conn, now=datetime.now(UTC) - timedelta(days=2))
        conn.execute("ALTER TABLE outbox DROP COLUMN engine_resolved_note")
        conn.execute("ALTER TABLE outbox DROP COLUMN engine_resolved_at")
        conn.commit()
    assert migration.run(path, status_only=True) == 0
    assert "engine_resolved_at" in capsys.readouterr().out
    with closing(sqlite3.connect(path)) as conn:
        assert "engine_resolved_at" not in ingest_outbox._columns(conn)  # --status changed nothing
    assert migration.run(path) == 0
    assert migration.run(path) == 0
    with closing(sqlite3.connect(path)) as conn:
        have = ingest_outbox._columns(conn)
    assert {"engine_resolved_at", "engine_resolved_note"} <= have


# -- review follow-up: resolve race, shell quoting, read-only pre-check, report wording -------


def _row(path, rid):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(
            "SELECT engine_status, engine_resolved_at FROM outbox WHERE rowid = ?", (rid,)
        ).fetchone()


def test_resolve_checks_the_symbol_in_the_same_statement_as_the_update(db_path):
    rid = _add(db_path, symbol="TCS")
    assert ingest_outbox.resolve_unconfirmed(rid, "x", path=db_path, symbol="INFY") is False
    assert _row(db_path, rid) == ("unconfirmed", None)
    assert ingest_outbox.resolve_unconfirmed(rid, "x", path=db_path, symbol="  tCs ") is True
    status, resolved = _row(db_path, rid)
    assert status == "unconfirmed" and resolved is not None


def test_a_row_that_turns_unconfirmed_after_the_read_is_not_resolved_under_a_wrong_symbol(
    db_path, monkeypatch, capsys
):
    rid = _add(db_path, symbol="TCS", status="claimed")
    real = ingest_outbox.fetch_unconfirmed

    def stale_read(path=None):
        shown = real(path)
        with closing(sqlite3.connect(db_path)) as conn:  # the row flips after the read
            conn.execute("UPDATE outbox SET engine_status = 'unconfirmed'")
            conn.commit()
        return [{"id": rid, "symbol": "INFY"}] + (shown or [])

    monkeypatch.setattr(ingest_outbox, "fetch_unconfirmed", stale_read)
    ingest_outbox.main(["--resolve", str(rid), "--symbol", "INFY", "--note", "x"])
    assert _row(db_path, rid) == ("unconfirmed", None)


def test_the_instruction_quotes_the_symbol_for_a_shell(db_path):
    import shlex

    _add(db_path, symbol="M&M FIN")
    text = exits.instruction(exits.rows()[0])
    command = text.split("resolve the row: ")[1]
    argv = shlex.split(command)
    assert argv[argv.index("--symbol") + 1] == "M&M FIN"


def test_a_row_with_no_symbol_says_so_and_is_resolvable_with_the_symbol_checked(db_path):
    rid = _add(db_path, symbol="TCS")
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("UPDATE outbox SET symbol = NULL WHERE rowid = ?", (rid,))
        conn.commit()
    text = exits.instruction(exits.rows()[0])
    assert "no recorded symbol" in text and "--symbol -" not in text
    assert "--confirm-no-symbol" in text
    flat = ["--resolve", str(rid), "--symbol", "TCS", "--note", "flat", "--confirm-no-symbol"]
    assert ingest_outbox.main(flat) == 0
    assert exits.check()[1] == []


def test_resolve_never_creates_a_missing_database(tmp_path, capsys):
    missing = tmp_path / "typo.db"
    code = ingest_outbox.main(
        ["--resolve", "1", "--symbol", "TCS", "--note", "x", "--db-path", str(missing)]
    )
    out = capsys.readouterr().out
    assert code == 1 and not missing.exists()
    assert "not found" in out and "Traceback" not in out


def test_resolve_leaves_an_unmigrated_database_unchanged(tmp_path, capsys):
    old = tmp_path / "old.db"
    with closing(sqlite3.connect(old)) as conn:
        conn.executescript(alerts._SCHEMA)
        alerts._add_missing_columns(conn)
        conn.commit()
    before = _digest(old)
    cols = lambda: [  # noqa: E731
        r[1] for r in closing(sqlite3.connect(old)).__enter__().execute("PRAGMA table_info(outbox)")
    ]
    columns_before = cols()
    code = ingest_outbox.main(
        ["--resolve", "1", "--symbol", "TCS", "--note", "x", "--db-path", str(old)]
    )
    assert code == 1 and cols() == columns_before and _digest(old) == before


def test_the_report_carries_the_same_evidence_as_the_check(tmp_path, monkeypatch):
    missing = str(tmp_path / "none.db")
    result, found = exits.check(missing)
    assert "no outbox database found" in exits.report_text("2026-12-01", result, found)
    empty = str(tmp_path / "empty.db")
    sqlite3.connect(empty).close()
    result, found = exits.check(empty)
    assert "not migrated yet" in exits.report_text("2026-12-01", result, found)


# ---------------------------------------------------------------------------------------------
# an interrupted ENTRY (a BUY or SELL that may have been sent) is listed with entry wording
# ---------------------------------------------------------------------------------------------

ENTRY_NOTE = (
    "restart recovery: claimed entry not in the ledger, order may have been sent"
    " | tracked_position=none tracked"
)


def _add_entry(path, *, symbol="TCS", strategy="BREAKINGTRADE", status="unconfirmed"):
    with closing(sqlite3.connect(path)) as conn:
        cur = conn.execute(
            "INSERT INTO outbox (created_at, kind, symbol, strategy, message, delivered, scan, "
            "engine_status, engine_sig_id, engine_attempts, engine_claimed_at, engine_note) "
            "VALUES ('2026-12-01 10:30:00', 'trade_signal', ?, ?, ?, 0, 'Runaway', ?, ?, 1, "
            "'2026-12-01 10:30:02', ?)",
            (
                symbol,
                strategy,
                f"{strategy} LONG\nSymbol: {symbol}\nEntry: 100.0\nSL: 99.0\nTP: 102.0",
                status,
                f"BTO{symbol}",
                ENTRY_NOTE,
            ),
        )
        conn.commit()
        assert cur.lastrowid is not None
        return cur.lastrowid


def test_an_unconfirmed_entry_is_listed_with_entry_wording_not_exit_wording(db_path):
    rid = _add_entry(db_path)
    result, found = exits.check()
    assert result.status == ops_model.FAIL and [r["id"] for r in found] == [rid]
    assert found[0]["entry"] is True and found[0]["partial"] is False
    assert " ENTRY " in result.evidence and "PARTIAL" not in result.evidence
    head = exits.headline(found)
    assert head.startswith("ACTION REQUIRED: 1 entry not confirmed")
    assert "may or may not have bought" in head and "sold" not in head
    text = exits.render(found, "2026-12-01")
    assert text.startswith("# ACTION REQUIRED, 2026-12-01: 1 unconfirmed order(s)")
    assert f"## Row {rid}: BREAKINGTRADE TCS (ENTRY)" in text and "PARTIAL EXIT" not in text
    assert "- Kind: trade_signal" in text and "- Signal id: BTOTCS" in text
    assert "entry order may have been sent" in text
    assert f"--resolve {rid} --symbol TCS --note" in text


def test_entries_and_exits_together_are_counted_separately(db_path):
    _add(db_path)
    _add_entry(db_path, symbol="INFY")
    _, found = exits.check()
    head = exits.headline(found)
    assert head.startswith("ACTION REQUIRED: 1 exit and 1 entry not confirmed")
    assert "sold or bought" in head
    assert exits.render(found, "2026-12-01").startswith(
        "# ACTION REQUIRED, 2026-12-01: 2 unconfirmed order(s)"
    )


def test_an_exit_only_list_keeps_the_exit_wording(db_path):
    _add(db_path)
    _, found = exits.check()
    assert found[0]["entry"] is False
    assert exits.headline(found).startswith("ACTION REQUIRED: 1 exit not confirmed")
    assert exits.render(found, "2026-12-01").startswith("# ACTION REQUIRED, 2026-12-01: 1 unconf")
    assert "unconfirmed exit(s)" in exits.render(found, "2026-12-01")


def test_the_close_day_logs_step_is_red_for_an_unconfirmed_entry(db_path, tmp_path, monkeypatch):
    _add_entry(db_path)
    result = _logs_run(monkeypatch, tmp_path)
    assert result["verdict"] == "RED"
    assert result["checks"][0]["name"] == "unconfirmed exits"
    assert result["checks"][0]["status"] == "FAIL"
    md = (tmp_path / "logs-2026-12-01.md").read_text(encoding="utf-8")
    assert "ACTION REQUIRED: 1 entry not confirmed" in md.split("## Details")[0]
    report = (tmp_path / "unconfirmed-exits-2026-12-01.md").read_text(encoding="utf-8")
    assert "(ENTRY)" in report


def test_an_operator_can_resolve_an_unconfirmed_entry_and_it_leaves_the_list(db_path):
    rid = _add_entry(db_path)
    assert (
        ingest_outbox.main(
            [
                "--resolve",
                str(rid),
                "--symbol",
                "TCS",
                "--note",
                "flat at the broker",
                "--db-path",
                db_path,
            ]
        )
        == 0
    )
    _, found = exits.check()
    assert found == []
    with closing(sqlite3.connect(db_path)) as conn:
        status = conn.execute("SELECT engine_status FROM outbox WHERE rowid = ?", (rid,)).fetchone()
    assert status[0] == "unconfirmed"  # still never resent


# -- follow-up: no-symbol rows need the flag, resolve never alters a schema ---------------------


def _null_symbol_row(db_path):
    rid = _add(db_path, symbol="TCS")
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("UPDATE outbox SET symbol = NULL WHERE rowid = ?", (rid,))
        conn.commit()
    return rid


def test_a_row_with_no_symbol_is_refused_without_the_flag(db_path, capsys):
    rid = _null_symbol_row(db_path)
    args = ["--resolve", str(rid), "--symbol", "TCS", "--note", "flat"]
    assert ingest_outbox.main(args) == 1
    out = capsys.readouterr().out
    assert "no recorded symbol" in out and "--confirm-no-symbol" in out
    assert _row(db_path, rid) == ("unconfirmed", None)


def test_the_function_refuses_a_no_symbol_row_without_symbol_and_flag(db_path):
    rid = _null_symbol_row(db_path)
    assert ingest_outbox.resolve_unconfirmed(rid, "x", path=db_path) is False
    assert ingest_outbox.resolve_unconfirmed(rid, "x", path=db_path, symbol="TCS") is False
    assert ingest_outbox.resolve_unconfirmed(rid, "x", path=db_path, symbol="  ") is False
    assert _row(db_path, rid) == ("unconfirmed", None)
    done = ingest_outbox.resolve_unconfirmed(
        rid, "x", path=db_path, symbol="TCS", confirm_no_symbol=True
    )
    assert done is True


def test_the_flag_does_not_loosen_a_row_that_has_a_symbol(db_path, capsys):
    rid = _add(db_path, symbol="TCS")
    flag = ["--note", "x", "--confirm-no-symbol"]
    assert ingest_outbox.main(["--resolve", str(rid), "--symbol", "INFY", *flag]) == 1
    assert _row(db_path, rid) == ("unconfirmed", None)
    assert ingest_outbox.main(["--resolve", str(rid), "--symbol", "TCS", *flag]) == 0


def test_resolve_never_adds_columns_to_an_unmigrated_database(tmp_path):
    old = tmp_path / "old.db"
    with closing(sqlite3.connect(old)) as conn:
        conn.executescript(alerts._SCHEMA)
        alerts._add_missing_columns(conn)
        conn.commit()

    def cols():
        with closing(sqlite3.connect(old)) as conn:
            return [r[1] for r in conn.execute("PRAGMA table_info(outbox)")]

    before, digest = cols(), _digest(old)
    assert ingest_outbox.resolve_unconfirmed(1, "x", path=str(old), symbol="TCS") is False
    assert cols() == before and "engine_resolved_at" not in cols()
    assert _digest(old) == digest
