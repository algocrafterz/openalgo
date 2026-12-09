"""history_gap: which completed session is missing from the 1-minute store (read-only).

The store is a temp DuckDB file read through the same helper the open-day check uses
(readiness._history_read); the calendar is the real NSE calendar or a small fake. The real
db/historify.duckdb is never opened.
"""

from __future__ import annotations

import datetime as dt
from datetime import datetime

import duckdb
import pytest

from signal_engine.backtest.data_readiness.calendar import CalendarError
from signal_engine.ops import history_gap, readiness
from signal_engine.ops.model import IST

pytestmark = pytest.mark.filterwarnings("ignore")


def at(day: str, hhmm: str) -> datetime:
    return datetime.strptime(f"{day} {hhmm}", "%Y-%m-%d %H:%M").replace(tzinfo=IST)


def epoch(day: str, hhmm: str) -> int:
    return int(at(day, hhmm).timestamp())


# ---- last_completed_session on the REAL NSE calendar --------------------------------------


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (("2026-12-08", "08:36"), "2026-12-07"),  # the incident morning: Tuesday -> Monday
        (("2026-12-07", "08:36"), "2026-12-04"),  # Monday morning -> Friday, never Sat/Sun
        (("2026-12-09", "08:36"), "2026-12-08"),  # Wednesday -> Tuesday
        (("2026-12-05", "10:00"), "2026-12-04"),  # Saturday -> Friday
        (("2026-12-06", "10:00"), "2026-12-04"),  # Sunday -> Friday
        (("2026-12-07", "15:39"), "2026-12-04"),  # today is not complete before 15:40
        (("2026-12-07", "15:40"), "2026-12-07"),  # ... and is from 15:40
        (("2026-11-25", "08:36"), "2026-11-23"),  # 2026-11-24 is an NSE holiday
        (("2026-11-24", "10:00"), "2026-11-23"),  # on the holiday itself
        (("2026-12-28", "08:36"), "2026-12-24"),  # Fri 12-25 holiday + weekend
        (("2026-12-25", "10:00"), "2026-12-24"),
    ],
)
def test_last_completed_session_on_the_real_calendar(now, expected):
    got = history_gap.last_completed_session(at(*now))
    assert got == dt.date.fromisoformat(expected)


def test_a_morning_run_never_names_today():
    for day in ("2026-12-07", "2026-12-08", "2026-12-09", "2026-11-25", "2026-12-28"):
        assert history_gap.last_completed_session(at(day, "08:36")) < dt.date.fromisoformat(day)


class FakeCalendar:
    def __init__(self, sessions, specials=()):
        self._sessions = sorted(sessions)
        self.specials = dict.fromkeys(specials)

    def expected_sessions(self, start, end):
        return tuple(d for d in self._sessions if start <= d <= end)


def test_a_special_session_is_not_history():
    mon, tue = dt.date(2026, 11, 9), dt.date(2026, 11, 10)
    cal = FakeCalendar([mon, tue], specials=[tue])  # an evening Muhurat session
    assert history_gap.last_completed_session(at("2026-11-11", "08:36"), cal) == mon


def test_no_session_in_range_is_none():
    assert history_gap.last_completed_session(at("2026-12-08", "08:36"), FakeCalendar([])) is None


def test_past_the_calendar_the_check_is_unavailable_not_guessed():
    with pytest.raises(history_gap.HistoryCheckUnavailable, match="calendar"):
        history_gap.check(at("2027-01-04", "08:36"), symbols=["A"], path="/nonexistent.duckdb")


# ---- classify and check on a temp DuckDB through the readiness reader ---------------------


def make_store(path, spec: dict[str, list[tuple[str, str, str]]]):
    """spec: symbol -> [(day, first HH:MM, last HH:MM)] one 1-minute bar per minute, inclusive."""
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE market_data (symbol VARCHAR, exchange VARCHAR, interval VARCHAR, "
        "timestamp BIGINT, close DOUBLE)"
    )
    for symbol, spans in spec.items():
        for day, first, last in spans:
            t0, t1 = epoch(day, first), epoch(day, last)
            con.execute(
                "INSERT INTO market_data SELECT ?, 'NSE', '1m', t, 100.0 "
                "FROM range(?, ?, 60) AS r(t)",
                [symbol, t0, t1 + 60],
            )
    con.close()
    return str(path)


FULL = ("09:15", "15:29")  # 375 bars, like a real session
NOW = at("2026-12-08", "08:36")
SESSION = dt.date(2026, 12, 7)


def run_check(store, symbols, now=NOW):
    return history_gap.check(now, symbols=symbols, path=store)


def test_the_incident_session_is_missing_for_every_stock(tmp_path):
    store = make_store(
        tmp_path / "h.duckdb",
        {s: [("2026-12-04", *FULL)] for s in ("AAA", "BBB", "CCC")},
    )
    gap = run_check(store, ["AAA", "BBB", "CCC"])
    assert gap.session == SESSION and gap.total == 3
    assert list(gap.behind) == ["AAA", "BBB", "CCC"] and not gap.needs_repair
    assert gap.behind["AAA"] == "last bar 2026-12-04"
    assert not gap.complete and gap.missing == ["AAA", "BBB", "CCC"]


def test_a_complete_previous_session_is_complete(tmp_path):
    store = make_store(
        tmp_path / "h.duckdb", {s: [("2026-12-04", *FULL), ("2026-12-07", *FULL)] for s in "AB"}
    )
    gap = run_check(store, ["A", "B"])
    assert gap.complete and gap.missing == [] and gap.total == 2


def test_some_stocks_complete_some_missing_names_the_missing_ones(tmp_path):
    store = make_store(
        tmp_path / "h.duckdb",
        {
            "OK1": [("2026-12-04", *FULL), ("2026-12-07", *FULL)],
            "GONE": [("2026-12-04", *FULL)],
            "OK2": [("2026-12-07", *FULL)],
        },
    )
    gap = run_check(store, ["OK1", "GONE", "OK2"])
    assert gap.missing == ["GONE"] and gap.total == 3


def test_a_partly_stored_session_needs_repair_not_a_daily_download(tmp_path):
    store = make_store(
        tmp_path / "h.duckdb",
        {
            "SHORT": [("2026-12-07", "09:15", "11:00")],  # 106 bars: cut off mid-session
            "NOLATE": [("2026-12-07", "09:15", "15:00")],  # 346 bars, last bar before 15:10
            "EDGE": [("2026-12-07", "09:15", "15:10")],  # 356 bars, last 15:10: complete
        },
    )
    gap = run_check(store, ["SHORT", "NOLATE", "EDGE"])
    assert not gap.behind
    assert set(gap.needs_repair) == {"SHORT", "NOLATE"}
    assert "106 bars" in gap.needs_repair["SHORT"]


def test_exactly_324_continuous_bars_to_1510_is_complete_323_is_not(tmp_path):
    store = make_store(
        tmp_path / "h.duckdb",
        {
            "N324": [("2026-12-07", "09:15", "14:37"), ("2026-12-07", "15:10", "15:10")],
            "N323": [("2026-12-07", "09:15", "14:36"), ("2026-12-07", "15:10", "15:10")],
        },
    )
    # 09:15-14:37 is 323 bars plus the 15:10 bar = 324 (complete); one fewer = 323 (not)
    gap = run_check(store, ["N324", "N323"])
    assert list(gap.needs_repair) == ["N323"]


def test_todays_partial_bars_never_count_for_the_session(tmp_path):
    # 12-07 absent; today (12-08) has a few bars. They are not the session and not a gap fix.
    store = make_store(
        tmp_path / "h.duckdb",
        {"AAA": [("2026-12-04", *FULL), ("2026-12-08", "09:15", "09:20")]},
    )
    gap = run_check(store, ["AAA"], now=at("2026-12-08", "09:25"))
    assert gap.session == SESSION and not gap.complete
    # the newest bar is today, so the daily download (dates only) would skip it: needs_repair
    assert list(gap.needs_repair) == ["AAA"] and not gap.behind


def test_a_stock_with_no_rows_at_all_is_reported(tmp_path):
    store = make_store(tmp_path / "h.duckdb", {"AAA": [("2026-12-07", *FULL)]})
    gap = run_check(store, ["AAA", "NEW"])
    assert list(gap.needs_repair) == ["NEW"] and "no 1-minute bars" in gap.needs_repair["NEW"]


def test_monday_morning_checks_friday_not_the_weekend(tmp_path):
    store = make_store(tmp_path / "h.duckdb", {"AAA": [("2026-12-03", *FULL)]})
    gap = run_check(store, ["AAA"], now=at("2026-12-07", "08:36"))
    assert gap.session == dt.date(2026, 12, 4) and list(gap.behind) == ["AAA"]


def test_the_holiday_is_skipped_in_the_check(tmp_path):
    store = make_store(tmp_path / "h.duckdb", {"AAA": [("2026-11-23", *FULL)]})
    gap = run_check(store, ["AAA"], now=at("2026-11-25", "08:36"))  # 11-24 is a holiday
    assert gap.session == dt.date(2026, 11, 23) and gap.complete


def test_a_missing_store_or_unreadable_file_is_unavailable_not_a_verdict(tmp_path):
    with pytest.raises(history_gap.HistoryCheckUnavailable, match="does not exist"):
        run_check(str(tmp_path / "none.duckdb"), ["AAA"])
    bad = tmp_path / "bad.duckdb"
    bad.write_bytes(b"not a duckdb file" * 100)
    with pytest.raises(history_gap.HistoryCheckUnavailable, match="cannot be read"):
        run_check(str(bad), ["AAA"])


def test_the_reader_is_read_only_and_the_file_is_unchanged(tmp_path):
    store = make_store(tmp_path / "h.duckdb", {"AAA": [("2026-12-04", *FULL)]})
    before = open(store, "rb").read()
    run_check(store, ["AAA"])
    assert open(store, "rb").read() == before


def test_the_gate_and_the_check_use_the_same_thresholds():
    from signal_engine.pipeline import context

    assert context.MIN_CONTINUOUS_BARS == 324 and context.LAST_CONTINUOUS_BAR == dt.time(15, 10)
    # classify imports them from the engine: a drift in either is a drift in both
    src = open(history_gap.__file__, encoding="utf-8").read()
    assert "MIN_CONTINUOUS_BARS" in src and "LAST_CONTINUOUS_BAR" in src
    assert "324" not in src.replace("MIN_CONTINUOUS_BARS", "")  # no copied number


def test_the_stock_list_is_the_one_the_engine_warms_up(tmp_path, monkeypatch):
    seen = {}

    def reader(path, symbols, everything, previous):
        seen.update(symbols=symbols, everything=everything, previous=previous)
        return {
            "symbols": symbols,
            "found": {
                s: (epoch("2026-12-07", "15:29"), 375, epoch("2026-12-07", "15:14"))
                for s in symbols
            },
        }

    monkeypatch.setattr(readiness, "_history_symbols", lambda live: (["X", "Y"], False, ""))
    (tmp_path / "h.duckdb").write_bytes(b"")
    gap = history_gap.check(NOW, path=str(tmp_path / "h.duckdb"), reader=reader)
    assert seen == {"symbols": ["X", "Y"], "everything": False, "previous": "2026-12-07"}
    assert gap.complete and gap.total == 2


def test_names_shortens_long_lists():
    assert history_gap.names(["A", "B"]) == "A, B"
    assert history_gap.names([str(i) for i in range(10)], 3) == "0, 1, 2 and 7 more"
