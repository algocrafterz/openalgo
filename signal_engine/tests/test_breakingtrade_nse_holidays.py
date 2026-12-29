"""The BreakingTrade poller honours NSE holidays: no poll, no sign-in, no row, no alert.

The stored-data audit (2026-12-29) found snapshots dated 2026-09-14, 10-02, 10-20, 11-10 and
11-24, all NSE holidays, holding the previous session's numbers: the vendor keeps serving the
last session and the poller only knew weekends. The holiday list is checked in
(analysis/breakingtrade/nse_holidays.py) and cross-checked here against the repo's NSE calendar.
"""

from __future__ import annotations

from argparse import Namespace
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from signal_engine.analysis.breakingtrade import __main__ as poller
from signal_engine.analysis.breakingtrade import (
    alerts,
    critical,
    fetcher,
    nse_holidays,
    review,
    tp_watch,
)

HOLIDAYS_WITH_STORED_ROWS = ("2026-09-14", "2026-10-02", "2026-10-20", "2026-11-10", "2026-11-24")


class TestHolidayList:
    @pytest.mark.parametrize("day", HOLIDAYS_WITH_STORED_ROWS)
    def test_the_holidays_the_audit_found_rows_on_are_not_trading_days(self, day):
        assert nse_holidays.is_trading_day(date.fromisoformat(day)) is False
        assert nse_holidays.holiday_name(date.fromisoformat(day))

    def test_a_weekend_is_not_a_trading_day(self):
        assert nse_holidays.is_trading_day(date(2026, 12, 26)) is False  # Saturday
        assert nse_holidays.is_trading_day(date(2026, 12, 27)) is False  # Sunday

    def test_a_normal_weekday_is_a_trading_day(self):
        assert nse_holidays.is_trading_day(date(2026, 12, 30)) is True
        assert nse_holidays.holiday_name(date(2026, 12, 30)) is None

    def test_2027_is_covered_from_the_nse_circular(self):
        assert nse_holidays.covers(2027)
        assert nse_holidays.is_trading_day(date(2027, 1, 26)) is False  # Republic Day
        assert nse_holidays.is_trading_day(date(2027, 10, 29)) is False  # Diwali (Muhurat only)
        assert nse_holidays.is_trading_day(date(2027, 1, 1)) is True
        assert len([d for d in nse_holidays.NSE_HOLIDAYS if d.year == 2027]) == 10

    def test_every_listed_holiday_is_a_weekday(self):
        assert all(d.weekday() < 5 for d in nse_holidays.NSE_HOLIDAYS)

    def test_a_year_outside_the_list_falls_back_to_weekdays(self):
        assert not nse_holidays.covers(2028)
        assert nse_holidays.is_trading_day(date(2028, 1, 26)) is True

    def test_2026_matches_the_repo_nse_calendar(self):
        from signal_engine.backtest.data_readiness.calendar import HOLIDAY, load_calendar

        calendar = load_calendar()
        listed = {d for d in nse_holidays.NSE_HOLIDAYS if d.year == 2026}
        day, from_calendar = date(2026, 1, 1), set()
        while day.year == 2026:
            if day.weekday() < 5 and calendar.classify(day) == HOLIDAY:
                from_calendar.add(day)
            day += timedelta(days=1)
        assert listed == from_calendar


class TestPollerSchedule:
    def test_poller_trading_day_uses_the_holiday_list(self):
        assert poller.is_trading_day(date(2026, 10, 2)) is False
        assert poller.is_trading_day(date(2026, 10, 1)) is True

    def test_no_regular_or_burst_mark_on_a_holiday(self):
        assert poller._due_marks(date(2026, 11, 24)) == []
        assert poller._tail_burst_marks(date(2026, 11, 24)) == []
        assert poller.is_due(datetime(2026, 11, 24, 9, 20).time(), date(2026, 11, 24)) is False

    def test_marks_on_a_normal_day(self):
        assert poller._due_marks(date(2026, 11, 25))


@pytest.fixture(autouse=True)
def _own_instance_lock(monkeypatch, tmp_path):
    monkeypatch.setattr(poller, "_INSTANCE_LOCK_PATH", str(tmp_path / "poller.lock"))


class _HolidayRun:
    """Drives `_watch` on a holiday with every outward call recorded."""

    def __init__(self, monkeypatch, ticks):
        self.ticks = list(ticks)
        self.index = 0
        self.calls: list = []
        monkeypatch.setattr(poller, "_ist_now", lambda: self.ticks[self.index])
        monkeypatch.setattr(poller.signal, "signal", lambda *a, **k: None)
        self.logger = MagicMock()
        monkeypatch.setattr(poller, "_setup_logging", lambda: self.logger)
        monkeypatch.setattr(poller, "_stored_polls", lambda day: set())
        monkeypatch.setattr(poller, "_signals_sent_today", lambda: 0)
        monkeypatch.setattr(poller, "_fetch_and_report", self._record("fetch"))
        monkeypatch.setattr(poller, "_tail_burst_poll", self._record("burst"))
        monkeypatch.setattr(poller, "_tail_burst_wanted", lambda: True)
        monkeypatch.setattr(poller, "sleep", self._sleep)
        monkeypatch.setattr(review, "trading_mode", self._record("mode"))
        monkeypatch.setattr(tp_watch, "check", self._record("tp_watch"))
        monkeypatch.setattr(fetcher, "keepalive_session", self._record("keepalive"))
        monkeypatch.setattr(fetcher, "ScannerSession", self._record("session"))
        for name in ("prime_mode_cache", "alert_health", "alert_started", "alert_stopped"):
            monkeypatch.setattr(alerts, name, self._record(name))
        monkeypatch.setattr(critical.issues, "raise_issue", self._record("critical"))

    def _record(self, name):
        def call(*_a, **_k):
            self.calls.append(name)
            raise AssertionError(f"{name} called on a holiday")

        return call

    def _sleep(self, _seconds):
        self.index += 1
        if self.index >= len(self.ticks):
            raise KeyboardInterrupt

    def run(self) -> int:
        return poller._watch(Namespace(debug_dir=None, store=True, volume=True))


class TestHolidayWatch:
    def test_a_holiday_start_idles_quietly_until_the_stop_time(self, monkeypatch):
        # 09:10 AutoStart on 2026-11-24 (Guru Nanak Jayanti), then one tick per minute.
        start = datetime(2026, 11, 24, 9, 10)
        ticks = [start + timedelta(minutes=m) for m in range(0, 375)]  # to 15:24
        run = _HolidayRun(monkeypatch, ticks)
        assert run.run() == 0
        assert run.calls == []
        assert ticks[run.index].time() >= poller.AUTO_STOP_TIME  # held the lock all day
        logged = " ".join(str(c) for c in run.logger.info.call_args_list)
        assert "not an NSE trading day" in logged

    def test_a_weekend_start_idles_the_same_way(self, monkeypatch):
        ticks = [datetime(2026, 12, 26, 9, 10) + timedelta(minutes=m) for m in range(0, 5)]
        run = _HolidayRun(monkeypatch, ticks)
        assert run.run() == 0
        assert run.calls == []


class TestHolidayFetch:
    def test_fetch_and_report_on_a_holiday_signs_in_to_nothing_and_stores_nothing(
        self, monkeypatch
    ):
        from signal_engine.analysis.breakingtrade import store

        monkeypatch.setattr(poller, "_ist_now", lambda: datetime(2026, 10, 2, 10, 20))
        session = MagicMock()
        monkeypatch.setattr(store, "save_snapshot", MagicMock(side_effect=AssertionError))
        assert poller._fetch_and_report(True, True, None, session=session) is None
        session.fetch.assert_not_called()

    def test_burst_poll_on_a_holiday_fetches_nothing(self, monkeypatch):
        monkeypatch.setattr(poller, "_ist_now", lambda: datetime(2026, 10, 2, 10, 17))
        session = MagicMock()
        seen, stored, note = poller._tail_burst_poll(session)
        assert (seen, stored) == (None, None) and "not an NSE trading day" in note
        session.fetch_api_only.assert_not_called()
