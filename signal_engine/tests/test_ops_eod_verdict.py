"""EOD VERDICT line (ops/logs.eod_verdict): one line per day from the 14:40-15:00 engine log."""

import json

import pytest

from signal_engine.ops import logs

DAY = "2026-10-22"
PASS_LINE = (
    "2026-10-22 14:46:10 | INFO | EOD DAY SUMMARY eod_time=14:45 strategies=ORB eligible=2 exit_attempts=2 "
    "closed=2 partial=0 still_open=0 unverifiable=0 unresolved_exposure=0 working_stops_remaining=0 "
    "account_wide_ops=0 operational=PASS exit=PASS held=0\n"
)


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(logs, "SE_LOGS", str(tmp_path))
    return tmp_path


def _write(folder, lines, errors=()):
    (folder / f"signal_engine_analyze_{DAY}.log").write_text("".join(lines), encoding="utf-8")
    if errors:
        rows = [json.dumps({"time": f"{DAY}T14:46:00+05:30", "logger": "x", "message": m}) for m in errors]
        (folder / f"errors_{DAY}.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")


def _verdict(day=DAY, trading=True):
    return logs.eod_verdict(day, is_trading_day=lambda _d: trading)


def test_summary_present_uses_its_fields(folder):
    _write(folder, [PASS_LINE])
    assert _verdict() == f"EOD VERDICT {DAY} operational=PASS exit=PASS held=0 detail=eligible=2 closed=2"


def test_last_summary_of_the_day_wins(folder):
    fail = PASS_LINE.replace("operational=PASS exit=PASS", "operational=FAIL exit=UNRESOLVED").replace(
        "held=0", "held=1 failure=RuntimeError"
    ).replace("14:46:10", "14:50:00")
    _write(folder, [PASS_LINE, fail])
    out = _verdict()
    assert "operational=FAIL exit=UNRESOLVED held=1" in out and "failure=RuntimeError" in out
    assert out.count("\n") == 0


def test_held_is_reported_apart(folder):
    held = PASS_LINE.replace("exit=PASS held=0", "exit=NOT_TESTED held=3")
    _write(folder, [held])
    assert "operational=PASS exit=NOT_TESTED held=3" in _verdict()


def test_summary_absent_on_a_session_day_is_fail_unknown(folder):
    _write(folder, ["2026-10-22 14:46:10 | INFO | something else\n"])
    assert _verdict() == f"EOD VERDICT {DAY} operational=FAIL exit=UNKNOWN held=unknown detail=no EOD DAY SUMMARY (missed pass)"


def test_missing_log_file_is_fail_unknown(folder):
    assert "operational=FAIL exit=UNKNOWN" in _verdict()


def test_summary_outside_the_window_does_not_count(folder):
    _write(folder, [PASS_LINE.replace("14:46:10", "15:30:00")])
    assert "no EOD DAY SUMMARY" in _verdict()


def test_time_exit_error_in_the_log_forces_fail(folder):
    _write(folder, [PASS_LINE, "2026-10-22 14:46:20 | ERROR | TIME EXIT ERROR: the scheduled time exit failed\n"])
    out = _verdict()
    assert "operational=FAIL exit=PASS" in out and "TIME EXIT ERROR" in out


def test_time_exit_error_in_the_errors_file_forces_fail(folder):
    _write(folder, [PASS_LINE], errors=["TIME EXIT ERROR: the scheduled time exit failed"])
    assert "operational=FAIL" in _verdict()


def test_weekend_is_skipped(folder):
    assert _verdict("2026-10-24", trading=False) == (
        "EOD VERDICT 2026-10-24 operational=SKIPPED exit=SKIPPED held=0 detail=weekend or NSE holiday"
    )


def test_real_calendar_skips_a_saturday_and_a_listed_holiday(folder, tmp_path):
    import sqlite3

    from signal_engine.ops import automation

    assert logs.eod_verdict("2026-10-24").startswith("EOD VERDICT 2026-10-24 operational=SKIPPED")
    db = tmp_path / "cal.db"
    con = sqlite3.connect(db)
    con.executescript(
        "CREATE TABLE market_holidays(id INTEGER, holiday_date TEXT, description TEXT);"
        "CREATE TABLE market_holiday_exchanges(holiday_id INTEGER, exchange_code TEXT);"
        "INSERT INTO market_holidays VALUES (1, '2026-10-22', 'test'); "
        "INSERT INTO market_holiday_exchanges VALUES (1, 'NSE');"
    )
    con.commit()
    con.close()
    out = logs.eod_verdict(DAY, is_trading_day=lambda d: automation.is_trading_day(d, db_path=str(db)))
    assert "operational=SKIPPED exit=SKIPPED" in out


@pytest.mark.parametrize(
    "bad",
    [
        "2026-10-22 14:46:10 | INFO | EOD DAY SUMMARY\n",
        "2026-10-22 14:46:10 | INFO | EOD DAY SUMMARY operational=MAYBE exit=PASS held=0\n",
        "2026-10-22 14:46:10 | INFO | EOD DAY SUMMARY operational=PASS exit=PASS held=x\n",
        "2026-10-22 14:46:10 | INFO | EOD DAY SUMMARY === = a=\n",
        # a summary from before this change has no verdict fields
        PASS_LINE.replace(" operational=PASS exit=PASS held=0", ""),
    ],
)
def test_malformed_summary_is_safe(folder, bad):
    _write(folder, [bad])
    out = _verdict()
    assert out == f"EOD VERDICT {DAY} operational=FAIL exit=UNKNOWN held=unknown detail=unreadable EOD DAY SUMMARY"
