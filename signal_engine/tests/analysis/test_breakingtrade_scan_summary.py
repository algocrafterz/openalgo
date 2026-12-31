"""scan_summary (breadth per stored poll) and the archive-only late polls: data capture only.

Temp DBs only; the production breakingtrade.db is never opened.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, time
from types import SimpleNamespace

import pandas as pd
import pytest

from signal_engine.analysis.breakingtrade import __main__ as poller
from signal_engine.analysis.breakingtrade import store

DAY = datetime(2026, 10, 14, 13, 20)  # a Wednesday


@pytest.fixture
def temp_db(monkeypatch, tmp_path):
    path = tmp_path / "bt.db"
    monkeypatch.setattr(store, "_DB_PATH", str(path))
    return path


def _frame(changes, raw_time="2026-10-14 13:16 IST"):
    return pd.DataFrame(
        {
            "symbol": [f"S{i}" for i in range(len(changes))],
            "change_pct": changes,
            "raw_time": [raw_time] * len(changes),
        }
    )


def _rows(path):
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("SELECT * FROM scan_summary")]


def test_summary_counts_and_idempotent(temp_db):
    stamp = datetime(2026, 10, 14, 13, 16)
    frame = _frame([1.2, 0.5, -0.3, 0.0, None, 2.0])
    assert store.record_scan_summary(frame, stamp) is True
    assert store.record_scan_summary(frame, stamp) is True  # same stamp: updated, not doubled
    (row,) = _rows(temp_db)
    assert row["captured_at"] == "2026-10-14 13:16:00"
    assert (row["rows_total"], row["advancers"], row["decliners"], row["unchanged"]) == (6, 3, 1, 1)
    assert row["net"] == 2
    assert row["bullish_hits"] is None and row["bearish_hits"] is None


def test_summary_hit_counts_and_null_does_not_overwrite(temp_db):
    stamp = datetime(2026, 10, 14, 13, 16)
    with store._connect() as conn:
        conn.executemany(
            "INSERT INTO scan_hits VALUES (?, ?, ?, ?, 0)",
            [
                ("2026-10-14 13:16:00", "A", "up", "S0"),
                ("2026-10-14 13:16:00", "B", "up", "S0"),  # same symbol twice: counted once
                ("2026-10-14 13:16:00", "B", "up", "S1"),
                ("2026-10-14 13:16:00", "C", "down", "S2"),
            ],
        )
    frame = _frame([1.0, -1.0])
    store.record_scan_summary(frame, stamp, with_hits=True)
    (row,) = _rows(temp_db)
    assert (row["bullish_hits"], row["bearish_hits"]) == (2, 1)
    store.record_scan_summary(frame, stamp)  # a later hit-less write keeps the counts
    (row,) = _rows(temp_db)
    assert (row["bullish_hits"], row["bearish_hits"]) == (2, 1)


def test_summary_zero_hits_is_zero_not_null(temp_db):
    store.record_scan_summary(_frame([1.0]), datetime(2026, 10, 14, 10, 0), with_hits=True)
    (row,) = _rows(temp_db)
    assert (row["bullish_hits"], row["bearish_hits"]) == (0, 0)


def test_summary_writer_never_raises(monkeypatch, temp_db):
    def boom():
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(store, "_connect", boom)
    assert store.record_scan_summary(_frame([1.0]), DAY) is False
    # a frame that is not a frame at all
    assert store.record_scan_summary(None, DAY) is False


def test_summary_missing_change_column(temp_db):
    store.record_scan_summary(pd.DataFrame({"symbol": ["A", "B"]}), DAY)
    (row,) = _rows(temp_db)
    assert row["rows_total"] == 2 and row["advancers"] is None and row["net"] is None


def test_late_marks_are_after_regular_windows_and_before_stop(monkeypatch):
    monkeypatch.setattr(poller, "is_trading_day", lambda day: True)
    marks = [m.strftime("%H:%M") for m in poller._late_archive_marks(DAY.date())]
    assert marks == ["12:46", "13:16", "13:46", "14:16", "14:46", "15:16"]
    assert all(m.time() > poller.LAST_REGULAR_MARK for m in poller._late_archive_marks(DAY.date()))
    assert all(m.time() < poller.AUTO_STOP_TIME for m in poller._late_archive_marks(DAY.date()))
    # regular schedule untouched: nothing regular after 12:16
    assert not poller.is_due(time(12, 46)) and not poller.is_due(time(13, 16))
    assert not any(m.time() > poller.LAST_REGULAR_MARK for m in poller._due_marks(DAY.date()))
    monkeypatch.setattr(poller, "LATE_ARCHIVE_ENABLED", False)
    assert poller._late_archive_marks(DAY.date()) == []
    monkeypatch.setattr(poller, "LATE_ARCHIVE_ENABLED", True)
    monkeypatch.setattr(poller, "is_trading_day", lambda day: False)
    assert poller._late_archive_marks(DAY.date()) == []


def test_due_late_archive_once_inside_grace(monkeypatch):
    monkeypatch.setattr(poller, "is_trading_day", lambda day: True)
    mark = datetime(2026, 10, 14, 13, 16)
    assert poller._due_late_archive(datetime(2026, 10, 14, 13, 15, 59), set()) is None
    assert poller._due_late_archive(datetime(2026, 10, 14, 13, 16, 20), set()) == mark
    assert poller._due_late_archive(datetime(2026, 10, 14, 13, 16, 20), {mark}) is None
    assert poller._due_late_archive(datetime(2026, 10, 14, 13, 19, 0), set()) is None


class _Session:
    def __init__(self, snapshot):
        self.snapshot, self.api_note, self.calls, self.timeouts = snapshot, None, [], []

    def fetch_api_only(self, scanner="market_profile", timeout=None):
        self.calls.append(scanner)
        self.timeouts.append(timeout)
        return self.snapshot


def _snapshot(captured_at):
    frame = _frame([1.0, -2.0, 3.0])
    return SimpleNamespace(captured_at=captured_at, frame=frame, kind="market_profile")


def test_late_poll_stores_table_and_summary_only(monkeypatch, temp_db):
    monkeypatch.setattr(poller, "is_trading_day", lambda day: True)
    monkeypatch.setattr(poller, "_ist_now", lambda: datetime(2026, 10, 14, 13, 17))
    monkeypatch.setattr(poller, "check_fresh", lambda *_: None)
    saved = []
    monkeypatch.setattr(store, "save_snapshot", lambda s: saved.append(s.captured_at) or 3)
    monkeypatch.setattr(store, "is_duplicate_of_last", lambda s: False)
    monkeypatch.setattr(poller, "_stored_polls", lambda day: set())
    session = _Session(_snapshot(datetime(2026, 10, 14, 13, 16)))
    note = poller._late_archive_poll(session)
    assert "stored vendor table 13:16" in note
    assert session.calls == ["market_profile"]
    assert saved == [datetime(2026, 10, 14, 13, 16)]
    (row,) = _rows(temp_db)
    assert (row["advancers"], row["decliners"], row["net"]) == (2, 1, 1)
    assert row["bullish_hits"] is None


def test_late_poll_skips_when_stamp_already_stored(monkeypatch, temp_db):
    monkeypatch.setattr(poller, "is_trading_day", lambda day: True)
    monkeypatch.setattr(poller, "_ist_now", lambda: datetime(2026, 10, 14, 13, 17))
    monkeypatch.setattr(poller, "check_fresh", lambda *_: None)
    monkeypatch.setattr(poller, "_stored_polls", lambda day: {"13:16"})
    monkeypatch.setattr(store, "save_snapshot", lambda s: pytest.fail("must not store"))
    note = poller._late_archive_poll(_Session(_snapshot(datetime(2026, 10, 14, 13, 16))))
    assert "already stored" in note


def test_late_poll_json_unusable_is_a_skip(monkeypatch):
    monkeypatch.setattr(poller, "is_trading_day", lambda day: True)
    session = _Session(None)
    session.api_note = "session signed out"
    assert "JSON path not usable" in poller._late_archive_poll(session)


def test_late_poll_uses_a_short_vendor_timeout(monkeypatch, temp_db):
    monkeypatch.setattr(poller, "is_trading_day", lambda day: True)
    monkeypatch.setattr(poller, "_ist_now", lambda: datetime(2026, 10, 14, 13, 17))
    monkeypatch.setattr(poller, "check_fresh", lambda *_: None)
    monkeypatch.setattr(poller, "_stored_polls", lambda day: {"13:16"})
    session = _Session(_snapshot(datetime(2026, 10, 14, 13, 16)))
    poller._late_archive_poll(session)
    assert session.timeouts == [poller.LATE_ARCHIVE_FETCH_TIMEOUT_S] == [8.0]


def test_burst_poll_keeps_the_default_timeout(monkeypatch, temp_db):
    from signal_engine.analysis.breakingtrade import tail_watch

    monkeypatch.setattr(poller, "is_trading_day", lambda day: True)
    monkeypatch.setattr(poller, "_ist_now", lambda: datetime(2026, 10, 14, 13, 17))
    monkeypatch.setattr(poller, "check_fresh", lambda *_: None)
    monkeypatch.setattr(poller, "_stored_polls", lambda day: {"13:16"})
    monkeypatch.setattr(tail_watch, "emit", lambda *a, **k: 0)
    session = _Session(_snapshot(datetime(2026, 10, 14, 13, 16)))
    poller._tail_burst_poll(session)
    assert session.timeouts == [None]


def test_fetch_api_only_passes_the_timeout_to_the_http_client(monkeypatch):
    from signal_engine.analysis.breakingtrade import fetcher

    seen = []

    class _Boom(Exception):
        pass

    def fake_api(jsessionid, **kwargs):
        seen.append(kwargs)
        raise fetcher.api_scan.ApiError("stop here")

    monkeypatch.setattr(fetcher, "saved_jsessionid", lambda: "J")
    monkeypatch.setattr(fetcher.api_scan, "ApiSession", fake_api)
    session = fetcher.ScannerSession()
    assert session.fetch_api_only("market_profile", timeout=8.0) is None
    assert session.fetch_api_only("market_profile") is None
    assert seen == [{"timeout": 8.0}, {}]


def test_burst_poll_writes_scan_summary_after_tail_emit(monkeypatch, temp_db):
    from signal_engine.analysis.breakingtrade import tail_watch

    order = []
    monkeypatch.setattr(poller, "is_trading_day", lambda day: True)
    monkeypatch.setattr(poller, "_ist_now", lambda: datetime(2026, 10, 14, 13, 17))
    monkeypatch.setattr(poller, "check_fresh", lambda *_: None)
    monkeypatch.setattr(poller, "_stored_polls", lambda day: set())
    monkeypatch.setattr(store, "is_duplicate_of_last", lambda s: False)
    monkeypatch.setattr(store, "save_snapshot", lambda s: order.append("save") or 1)
    monkeypatch.setattr(tail_watch, "emit", lambda *a, **k: order.append("emit") or 0)
    real = store.record_scan_summary
    monkeypatch.setattr(
        store, "record_scan_summary", lambda *a, **k: order.append("summary") or real(*a, **k)
    )
    poller._tail_burst_poll(_Session(_snapshot(datetime(2026, 10, 14, 13, 16))))
    assert order == ["save", "emit", "summary"]
    assert len(_rows(temp_db)) == 1


def test_burst_poll_already_stored_writes_no_summary(monkeypatch, temp_db):
    from signal_engine.analysis.breakingtrade import tail_watch

    monkeypatch.setattr(poller, "is_trading_day", lambda day: True)
    monkeypatch.setattr(poller, "_ist_now", lambda: datetime(2026, 10, 14, 13, 17))
    monkeypatch.setattr(poller, "check_fresh", lambda *_: None)
    monkeypatch.setattr(poller, "_stored_polls", lambda day: {"13:16"})
    monkeypatch.setattr(tail_watch, "emit", lambda *a, **k: 0)
    poller._tail_burst_poll(_Session(_snapshot(datetime(2026, 10, 14, 13, 16))))
    assert not temp_db.exists() or "scan_summary" not in {
        r[0] for r in sqlite3.connect(temp_db).execute("SELECT name FROM sqlite_master")
    }


def test_regular_poll_writes_scan_summary_after_tail_emit_with_hits(monkeypatch, temp_db):
    from signal_engine.analysis.breakingtrade import alerts, entry_watch, flip_watch, tail_watch

    order = []
    snap = _snapshot(datetime(2026, 10, 14, 13, 16))

    class _Full(_Session):
        def fetch(self, scanner="market_profile", **kw):
            return snap

    monkeypatch.setattr(poller, "is_trading_day", lambda day: True)
    monkeypatch.setattr(poller, "_ist_now", lambda: datetime(2026, 10, 14, 13, 17))
    monkeypatch.setattr(poller, "check_fresh", lambda *_: None)
    monkeypatch.setattr(poller, "run_scans", lambda *a, **k: [])
    monkeypatch.setattr(poller, "_tpo_pos_watch", lambda *a, **k: None)
    monkeypatch.setattr(poller, "_emit_trade_signals", lambda *a, **k: 0)
    monkeypatch.setattr(store, "is_duplicate_of_last", lambda s: False)
    monkeypatch.setattr(store, "has_snapshot_before", lambda t: True)
    monkeypatch.setattr(store, "save_snapshot", lambda s: order.append("save") or 1)
    monkeypatch.setattr(store, "record_hits", lambda *a, **k: {"X": ["S0"]})
    monkeypatch.setattr(alerts, "alert_transitions", lambda *a, **k: order.append("alerts"))
    monkeypatch.setattr(flip_watch, "check", lambda *a, **k: order.append("flip") or 0)
    monkeypatch.setattr(entry_watch, "check", lambda *a, **k: order.append("entry") or 0)
    monkeypatch.setattr(tail_watch, "emit", lambda *a, **k: order.append("emit") or 0)
    real = store.record_scan_summary

    def summary(frame, at, **kw):
        order.append("summary")
        assert kw == {"with_hits": True}
        return real(frame, at, **kw)

    monkeypatch.setattr(store, "record_scan_summary", summary)
    poller._fetch_and_report(True, False, None, session=_Full(snap))
    assert order[-2:] == ["emit", "summary"] and order.count("summary") == 1
    assert len(_rows(temp_db)) == 1
