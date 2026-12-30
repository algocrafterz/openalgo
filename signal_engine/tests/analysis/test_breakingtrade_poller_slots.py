"""Each scheduled BreakingTrade poll mark is fetched once, and a post-close start stays quiet.

Two defects seen in signal_engine/logs/breakingtrade_poller.log:

- 2026-10-23: the 12:16 mark was fetched four times (12:17, 12:18, 12:18, 12:19). A stored
  snapshot is stamped with the vendor's own table time, not the mark, so the "already stored?"
  check looked for "12:16", found only "12:17", and re-polled every loop until the catch-up
  grace ran out.
- 2026-10-20 and 2026-10-22: the Windows watchdog re-ran `poller.sh start` every 5 minutes after
  the 15:20 auto-stop. Each start sent a STARTED and a stopped Telegram message (44 and 30 health
  messages on those days) and did no work.

BREAKINGTRADE-TAIL burst polls (2026-12-29): after each B-E TPO close the Market Profile table
is fetched every minute from close+1 to close+6 over the JSON path only (no browser, no sign-in,
no volume), until a table stamped at or after the close has been processed by tail_watch.

The real `_watch` loop runs against a scripted IST clock with every collaborator stubbed.
"""

from __future__ import annotations

from argparse import Namespace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest

from signal_engine.analysis.breakingtrade import __main__ as poller
from signal_engine.analysis.breakingtrade import alerts, fetcher, review, tp_watch


def _at(hour: int, minute: int, second: int = 0) -> datetime:
    """A Wednesday (2026-10-14) trading-day instant, naive IST like `_ist_now`."""
    return datetime(2026, 10, 14, hour, minute, second)


def _every_20s(start: datetime, count: int) -> list:
    return [start + timedelta(seconds=20 * i) for i in range(count)]


class _FakeSession:
    def __init__(self, debug_dir=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def _own_instance_lock(monkeypatch, tmp_path):
    """_watch takes flock(LOCK_EX | LOCK_NB) on _INSTANCE_LOCK_PATH and keeps the fd in a module
    global. A shared path (the old /dev/null) is one machine-wide file, so a second pytest
    process holding it made this process's _watch exit with 0 fetches. Every test gets its own
    lock file; a test that sets its own path (test_breakingtrade_login_guard.py) overrides it."""
    monkeypatch.setattr(poller, "_INSTANCE_LOCK_PATH", str(tmp_path / "poller.lock"))


def _latency_cfg(**changes):
    from signal_engine.common import latency_config

    base = dict(
        tail_settled_min_fresh_share=0.90,
        tail_burst_hard_timeout_minutes=6,
        tail_burst_interval_seconds=60,
        tail_check_concurrency=6,
        tail_quote_attempts=3,
        tail_quote_retry_seconds=0.0,
        trading_mode_cache_seconds=3.0,
    )
    base.update(changes)
    return latency_config.LatencyConfig(**base)


@pytest.fixture(autouse=True)
def _one_burst_poll_a_minute(monkeypatch):
    """The scripted-clock tests below describe the original schedule: one burst poll a minute,
    close+1 to close+6. The sub-minute cadence and the longer window have their own tests."""
    monkeypatch.setattr(poller, "_latency", lambda: _latency_cfg())


class _Run:
    """Drives `_watch` over a scripted clock; one loop iteration per clock tick."""

    def __init__(
        self,
        monkeypatch,
        ticks,
        stored=(),
        stamp_offset_minutes=1,
        fail_first=0,
        seen_offset_minutes=None,
        burst_offset_minutes=-3,
        burst_stores=None,
        tail_on=True,
    ):
        self.ticks = list(ticks)
        self.index = 0
        self.stored = set(stored)
        self.stamp_offset = stamp_offset_minutes
        self.fail_first = fail_first
        self.fetches = 0
        # Regular polls return (stamp, frame) as if tail_watch ran when seen_offset is set.
        self.seen_offset = seen_offset_minutes
        self.burst_offset = burst_offset_minutes
        self.burst_stores = burst_stores
        self.bursts: list = []
        self.started_alert = MagicMock()
        self.stopped_alert = MagicMock()
        self.mode_check = MagicMock(return_value=("analyze", True))

        monkeypatch.setattr(poller, "_ist_now", lambda: self.ticks[self.index])
        monkeypatch.setattr(poller.signal, "signal", lambda *a, **k: None)
        monkeypatch.setattr(poller, "_setup_logging", lambda: MagicMock())
        monkeypatch.setattr(poller, "_stored_polls", lambda day: set(self.stored))
        monkeypatch.setattr(poller, "_signals_sent_today", lambda: 0)
        monkeypatch.setattr(poller, "_fetch_and_report", self._fetch)
        monkeypatch.setattr(poller, "_tail_burst_poll", self._burst)
        monkeypatch.setattr(poller, "_tail_burst_wanted", lambda: tail_on)
        # No tail is left undecided unless a test says so.
        monkeypatch.setattr(poller, "_tail_still_pending", lambda frame, letter, day: False)
        monkeypatch.setattr(poller, "sleep", self._sleep)
        monkeypatch.setattr(review, "trading_mode", self.mode_check)
        monkeypatch.setattr(tp_watch, "check", lambda now: 0)
        for name in ("prime_mode_cache", "alert_health"):
            monkeypatch.setattr(alerts, name, MagicMock())
        monkeypatch.setattr(alerts, "alert_started", self.started_alert)
        monkeypatch.setattr(alerts, "alert_stopped", self.stopped_alert)
        monkeypatch.setattr(fetcher, "ScannerSession", _FakeSession)

    def _fetch(self, *args, **kwargs):
        self.fetches += 1
        if self.fetches <= self.fail_first:
            raise RuntimeError("scanner page did not load")
        # The vendor stamps the table with its own time, which is not the scheduled mark.
        stamp = self.ticks[self.index] + timedelta(minutes=self.stamp_offset)
        self.stored.add(f"{stamp:%H:%M}")
        if self.seen_offset is not None:
            now = self.ticks[self.index]
            return now.replace(second=0) + timedelta(minutes=self.seen_offset), None
        return None

    def _burst(self, session):
        now = self.ticks[self.index]
        self.bursts.append(f"{now:%H:%M}")
        stamp = now.replace(second=0) + timedelta(minutes=self.burst_offset)
        stored = None
        if self.burst_stores is not None:
            stored = self.burst_stores
            self.stored.add(stored)
        return (stamp, None), stored, "test burst"

    def _sleep(self, seconds):
        self.index += 1
        if self.index >= len(self.ticks):
            raise KeyboardInterrupt

    def run(self) -> int:
        return poller._watch(Namespace(debug_dir=None, store=True, volume=False))


class TestOneFetchPerMark:
    def test_a_late_vendor_stamp_does_not_repeat_the_mark(self, monkeypatch):
        # 12:16:50 through 12:20:50 - the whole catch-up grace of the 12:16 mark.
        run = _Run(monkeypatch, _every_20s(_at(12, 16, 50), 13), stamp_offset_minutes=1)
        run.run()
        assert run.fetches == 1

    def test_an_early_vendor_stamp_does_not_repeat_the_mark(self, monkeypatch):
        run = _Run(monkeypatch, _every_20s(_at(12, 16, 10), 13), stamp_offset_minutes=-1)
        run.run()
        assert run.fetches == 1

    def test_a_failed_poll_is_retried_inside_the_grace(self, monkeypatch):
        run = _Run(monkeypatch, _every_20s(_at(12, 16, 10), 13), fail_first=1)
        run.run()
        assert run.fetches == 2

    def test_a_restart_after_a_late_stamped_poll_does_not_repeat_it(self, monkeypatch):
        run = _Run(monkeypatch, _every_20s(_at(12, 18, 0), 4), stored={"12:17"})
        run.run()
        assert run.fetches == 0

    def test_a_restart_with_nothing_stored_still_catches_up(self, monkeypatch):
        run = _Run(monkeypatch, _every_20s(_at(12, 18, 0), 4))
        run.run()
        assert run.fetches == 1

    def test_the_next_mark_is_still_polled(self, monkeypatch):
        ticks = _every_20s(_at(12, 1, 0), 3) + _every_20s(_at(12, 16, 0), 3)
        run = _Run(monkeypatch, ticks)
        run.run()
        assert run.fetches == 2


class TestStartAfterTheStopTime:
    def test_a_post_close_start_sends_no_alerts_and_no_api_call(self, monkeypatch):
        run = _Run(monkeypatch, [_at(15, 25, 0)])
        assert run.run() == 0
        run.started_alert.assert_not_called()
        run.stopped_alert.assert_not_called()
        run.mode_check.assert_not_called()
        assert run.fetches == 0

    def test_a_poller_running_into_the_stop_time_still_reports_the_day(self, monkeypatch):
        run = _Run(monkeypatch, [_at(15, 19, 50), _at(15, 20, 10)])
        assert run.run() == 0
        run.started_alert.assert_called_once()
        run.stopped_alert.assert_called_once()


class TestRegularMarks:
    """Morning-only capture (owner 2026-12-29): regular marks end at 12:16; 10:31, 12:31 and
    12:46 are gone; the 10:50/11:20/11:50 tail-retry marks are subsumed by the tail burst."""

    def test_the_morning_grid_ends_at_1216(self):
        marks = [f"{m:%H:%M}" for m in poller._due_marks(_at(10, 0).date())]
        for gone in ("10:31", "10:50", "11:20", "11:50", "12:31", "12:46"):
            assert gone not in marks
        grid = [f"{h:02d}:{m:02d}" for h in (9, 10) for m in range(0, 60, 5)]
        grid = [t for t in grid if "09:20" <= t <= "10:30"]
        assert marks == grid + ["10:46", "11:01", "11:16", "11:31", "11:46", "12:01", "12:16"]
        # 15 marks 09:20-10:30 (every 5), 7 marks 10:46-12:16.
        assert len(marks) == 22

    def test_no_mark_after_1216(self):
        marks = [f"{m:%H:%M}" for m in poller._due_marks(_at(10, 0).date())]
        assert max(marks) == "12:16"
        assert not [m for m in marks if m > "12:16"]
        for gone in ("14:50", "15:05", "15:10"):
            assert gone not in marks
        assert len(poller.POLL_WINDOWS) == 2

    def test_volume_is_read_after_each_session_closes(self):
        due = [m for m in poller._due_marks(_at(10, 0).date()) if poller._wants_volume(m)]
        # O 09:20, A 09:45, B 10:15 closes read about 10 min later; then :16/:46 and 12:16.
        assert [f"{m:%H:%M}" for m in due] == [
            "09:30", "09:55", "10:25", "10:46", "11:16", "11:46", "12:16",
        ]


class TestKeepaliveMorningOnly:
    """No vendor keepalive after the last regular mark: nothing polls after 12:16."""

    def _run(self, monkeypatch, start, minutes):
        calls = []
        monkeypatch.setattr(fetcher, "keepalive_session", lambda: calls.append(1) or ("ok", None))
        run = _Run(monkeypatch, _every_20s(start, minutes * 3))
        run.run()
        return calls

    def test_keepalive_still_runs_between_morning_polls(self, monkeypatch):
        assert len(self._run(monkeypatch, _at(11, 2, 0), 11)) == 1

    def test_no_keepalive_after_the_last_regular_mark(self, monkeypatch):
        assert self._run(monkeypatch, _at(12, 20, 0), 40) == []


#: Burst marks when no close settles early: close+1..close+6, minus the regular marks 10:20,
#: 10:46, 11:16 and 11:46, which already run tail_watch in that minute.
EXPECTED_BURST = [
    "10:16", "10:17", "10:18", "10:19", "10:21",
    "10:47", "10:48", "10:49", "10:50", "10:51",
    "11:17", "11:18", "11:19", "11:20", "11:21",
    "11:47", "11:48", "11:49", "11:50", "11:51",
]


class TestTailBurstSchedule:
    def test_burst_marks_are_close_plus_one_to_six_without_regular_minutes(self):
        burst = poller._tail_burst_marks(_at(10, 0).date())
        assert [f"{m:%H:%M}" for m, _letter in burst] == EXPECTED_BURST
        letters = [letter for _m, letter in burst]
        assert letters == ["B"] * 5 + ["C"] * 5 + ["D"] * 5 + ["E"] * 5
        regular = set(poller._due_marks(_at(10, 0).date()))
        assert not any(m in regular for m, _letter in burst)

    def test_at_most_six_polls_per_close_including_the_regular_one(self):
        day = _at(10, 0).date()
        regular = {f"{m:%H:%M}" for m in poller._due_marks(day)}
        for letter, close in poller._tail_closes(day):
            window = {f"{close + timedelta(minutes=m):%H:%M}" for m in range(1, 7)}
            burst = {f"{m:%H:%M}" for m, x in poller._tail_burst_marks(day) if x == letter}
            assert burst | (window & regular) == window and len(window) == 6

    def test_no_burst_marks_on_a_weekend(self):
        assert poller._tail_burst_marks(datetime(2026, 10, 17).date()) == []

    def test_burst_ends_inside_the_tail_late_window(self):
        from signal_engine.analysis.breakingtrade import tail_watch

        assert _latency_cfg().tail_burst_hard_timeout_minutes < tail_watch.TAIL_MAX_DELAY_MIN


class TestTailBurstLoop:
    def test_burst_polls_every_minute_until_a_post_close_table_is_processed(self, monkeypatch):
        # 10:46 regular poll stamped 10:42 (pre-close); bursts stamped 3 min behind the clock:
        # 10:47 -> 10:44 (not yet), 10:48 -> 10:45 (>= close 10:45) settles TPO C.
        ticks = _every_20s(_at(10, 46, 5), 3 * 7)
        run = _Run(monkeypatch, ticks, stamp_offset_minutes=-4, seen_offset_minutes=-4)
        run.run()
        assert run.fetches == 1
        assert sorted(set(run.bursts)) == ["10:47", "10:48"]
        assert len(run.bursts) == 2  # once per minute, never twice in a minute

    def test_a_regular_poll_that_settles_the_close_stops_the_burst(self, monkeypatch):
        # The 10:46 poll already carries a 10:45 table and tail_watch ran on it.
        ticks = _every_20s(_at(10, 46, 5), 3 * 7)
        run = _Run(monkeypatch, ticks, stamp_offset_minutes=-1, seen_offset_minutes=-1)
        run.run()
        assert run.fetches == 1 and run.bursts == []

    def test_an_undecided_tail_keeps_the_burst_going_to_close_plus_six(self, monkeypatch):
        ticks = _every_20s(_at(10, 46, 5), 3 * 10)  # to 10:55:45
        run = _Run(monkeypatch, ticks, stamp_offset_minutes=-1, seen_offset_minutes=-1)
        monkeypatch.setattr(poller, "_tail_still_pending", lambda frame, letter, day: True)
        run.run()
        assert run.bursts == ["10:47", "10:48", "10:49", "10:50", "10:51"]
        assert run.fetches == 1  # nothing after 10:51 until the 11:01 mark

    def test_b_burst_skips_the_regular_1020_minute(self, monkeypatch):
        ticks = _every_20s(_at(10, 15, 5), 3 * 8)  # 10:15:05 to 10:22:45
        # Every table stays stamped 10 min behind the clock, so B never settles: full burst.
        run = _Run(monkeypatch, ticks, stamp_offset_minutes=-10, seen_offset_minutes=-10,
                   burst_offset_minutes=-10)
        run.run()
        assert run.bursts == ["10:16", "10:17", "10:18", "10:19", "10:21"]
        assert run.fetches == 2  # 10:15 and 10:20 regular polls, each once

    def test_a_missed_burst_mark_is_dropped_not_fired_late(self, monkeypatch):
        # Restart at 10:49:30: the 10:47 and 10:48 burst marks are gone. The regular 10:46 mark
        # is still inside its 4-minute catch-up grace and goes first; the 10:49 burst mark is
        # still inside its own minute and runs on the next loop.
        ticks = _every_20s(_at(10, 49, 30), 3 * 4)
        run = _Run(monkeypatch, ticks, stored={"10:11"}, burst_offset_minutes=-10)
        run.run()
        assert run.fetches == 1
        assert run.bursts == ["10:49", "10:50", "10:51"]

    def test_a_start_after_the_burst_window_fires_nothing(self, monkeypatch):
        run = _Run(monkeypatch, _every_20s(_at(10, 52, 10), 6), stored={"10:42"})
        run.run()
        assert run.bursts == [] and run.fetches == 0

    def test_no_burst_while_the_tail_channel_is_off(self, monkeypatch):
        ticks = _every_20s(_at(10, 46, 5), 3 * 7)
        run = _Run(monkeypatch, ticks, stamp_offset_minutes=-4, tail_on=False)
        run.run()
        assert run.bursts == [] and run.fetches == 1

    def test_a_burst_stored_stamp_never_satisfies_a_regular_mark(self, monkeypatch):
        # A burst at 10:19 that stored a table stamped 10:20 must not swallow the 10:20 mark.
        ticks = _every_20s(_at(10, 19, 5), 6)
        run = _Run(monkeypatch, ticks, stored={"10:11"}, burst_offset_minutes=-10,
                   burst_stores="10:20")
        run.run()
        assert run.bursts == ["10:19"]
        assert run.fetches == 1

    def test_a_failed_burst_is_not_retried_inside_its_minute(self, monkeypatch):
        ticks = _every_20s(_at(10, 47, 0), 3)
        run = _Run(monkeypatch, ticks, stored={"10:42"})

        def boom(session):
            run.bursts.append("x")
            raise RuntimeError("endpoint down")

        monkeypatch.setattr(poller, "_tail_burst_poll", boom)
        run.run()
        assert run.bursts == ["x"]


class _Snap:
    def __init__(self, captured_at, frame=None):
        self.kind = "market_profile"
        self.captured_at = captured_at
        self.frame = frame if frame is not None else pd.DataFrame(
            {"symbol": ["TCS"], "price": [505.0], "tail_tpo": ["buy:C"]}
        )


class _ApiOnlySession:
    """Only fetch_api_only exists; anything else (browser fetch, volume) fails the test."""

    def __init__(self, snapshot, note=None):
        self.snapshot = snapshot
        self.api_note = note
        self.calls = []

    def fetch_api_only(self, scanner="market_profile"):
        self.calls.append(scanner)
        return self.snapshot

    def fetch(self, *args, **kwargs):  # pragma: no cover - must never be reached
        raise AssertionError("a burst poll must not use the browser-capable fetch")


class TestTailBurstPoll:
    @pytest.fixture
    def env(self, monkeypatch, tmp_path):
        from signal_engine.analysis.breakingtrade import store, tail_watch

        monkeypatch.setattr(store, "_DB_PATH", str(tmp_path / "breakingtrade.db"))
        store._connect().close()  # the live database always has its tables
        monkeypatch.setattr(poller, "_ist_now", lambda: _at(10, 48, 10))
        emitted = []
        monkeypatch.setattr(
            tail_watch, "emit", lambda frame, captured_at, now: emitted.append(captured_at) or 0
        )
        return SimpleNamespace(store=store, emitted=emitted)

    def test_market_profile_only_over_json_and_stored_once(self, env):
        session = _ApiOnlySession(_Snap(_at(10, 45)))
        seen, stored, note = poller._tail_burst_poll(session)
        assert session.calls == ["market_profile"]  # no volume scanner
        assert stored == "10:45" and seen[0] == _at(10, 45)
        assert env.emitted == [_at(10, 45)]
        assert poller._stored_polls(_at(10, 45).date()) == {"10:45"}

    def test_the_same_vendor_table_is_not_stored_twice(self, env, monkeypatch):
        session = _ApiOnlySession(_Snap(_at(10, 45)))
        poller._tail_burst_poll(session)
        saves = []
        monkeypatch.setattr(env.store, "save_snapshot", lambda snap: saves.append(snap))
        seen, stored, note = poller._tail_burst_poll(session)
        assert saves == [] and stored is None and "already stored" in note
        assert env.emitted == [_at(10, 45), _at(10, 45)]  # tail_watch still retries deferrals
        with env.store._connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM poll_data").fetchone()[0] == 1

    def test_signed_out_session_skips_quietly(self, env):
        session = _ApiOnlySession(None, note="session signed out")
        seen, stored, note = poller._tail_burst_poll(session)
        assert seen is None and stored is None and "session signed out" in note
        assert env.emitted == []

    def test_a_stale_table_raises_and_is_not_stored(self, env):
        session = _ApiOnlySession(_Snap(_at(10, 40)))
        with pytest.raises(poller.StaleSnapshot):
            poller._tail_burst_poll(session)
        assert poller._stored_polls(_at(10, 40).date()) == set()

    def test_fetch_api_only_never_opens_a_browser_or_touches_the_login_guard(self, monkeypatch):
        from signal_engine.analysis.breakingtrade import fetcher as real_fetcher
        from signal_engine.analysis.breakingtrade import login_guard

        session = real_fetcher.ScannerSession()
        monkeypatch.setattr(real_fetcher, "saved_jsessionid", lambda: None)

        def forbidden(*a, **k):
            raise AssertionError("burst poll must not start a browser or a sign-in")

        monkeypatch.setattr(session, "_ensure_browser", forbidden)
        monkeypatch.setattr(session, "_ensure_signed_in", forbidden)
        for name in ("reserve_attempt", "refusal", "note_session_drop"):
            monkeypatch.setattr(login_guard, name, forbidden)
        assert session.fetch_api_only("market_profile") is None
        assert session.api_note == "no saved session for today"


class TestTailProgress:
    def test_pre_close_table_does_not_settle(self):
        done = set()
        poller._note_tail_progress((_at(10, 44), None), done, _at(10, 47))
        assert "C" not in done

    def test_post_close_table_settles_its_close_and_earlier_ones(self, monkeypatch):
        monkeypatch.setattr(poller, "_tail_still_pending", lambda frame, letter, day: False)
        done = set()
        poller._note_tail_progress((_at(10, 45), None), done, _at(10, 48))
        assert done == {"B", "C"}

    def test_an_undecided_tail_of_that_letter_keeps_it_open(self, monkeypatch):
        monkeypatch.setattr(
            poller, "_tail_still_pending", lambda frame, letter, day: letter == "C"
        )
        done = set()
        poller._note_tail_progress((_at(10, 46), None), done, _at(10, 48))
        assert done == {"B"}

    def test_pending_reads_the_first_tail_and_the_decision(self, monkeypatch):
        decided = set()
        monkeypatch.setattr(alerts, "tail_decided_today", lambda s, d: s in decided)
        frame = pd.DataFrame(
            {"symbol": ["TCS", "INFY"], "tail_tpo": ["buy:A|sell:C", "buy:D"]}
        )
        assert poller._tail_still_pending(frame, "C", "2026-10-14") is True
        decided.add("TCS")
        assert poller._tail_still_pending(frame, "C", "2026-10-14") is False
        assert poller._tail_still_pending(frame, "D", "2026-10-14") is True
        assert poller._tail_still_pending(None, "C", "2026-10-14") is False


class TestTailWatchRepeatedCalls:
    """Burst polls call tail_watch.emit every minute with mostly the same table."""

    @pytest.fixture
    def market(self, monkeypatch, tmp_path):
        import signal_engine.common.config as se_config
        from signal_engine.analysis.breakingtrade import eod_summary, store
        from signal_engine.common.config import TelegramChannel
        from signal_engine.common.config import settings as real_settings

        monkeypatch.setattr(store, "_DB_PATH", str(tmp_path / "breakingtrade.db"))
        monkeypatch.setattr(alerts, "send", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
        monkeypatch.setattr(alerts, "_current_phase", lambda: "analyze")
        monkeypatch.setattr(
            se_config,
            "settings",
            SimpleNamespace(
                telegram_channels=(
                    TelegramChannel(
                        name="intraday-breakingtrade-tail-analyze", id=None, enabled=True
                    ),
                ),
                strategy_profiles={
                    "BREAKINGTRADE-TAIL": dict(real_settings.strategy_profiles["BREAKINGTRADE-TAIL"])
                },
            ),
        )
        feed = {"bars": {}, "calls": 0}

        def fetch_bars(symbol, day, exchange="NSE"):
            feed["calls"] += 1
            if symbol not in feed["bars"]:
                raise RuntimeError("Connection refused")
            return feed["bars"][symbol]

        monkeypatch.setattr("signal_engine.analysis.breakingtrade.validate.fetch_bars", fetch_bars)
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda s, exchange="NSE": 506.0)
        monkeypatch.setattr(
            "signal_engine.analysis.breakingtrade.tail_watch.record_not_traded",
            lambda *a, **k: False,
        )
        return feed

    def test_bars_down_then_up_queues_once_inside_the_burst(self, market):
        from signal_engine.analysis.breakingtrade import tail_watch, trigger
        from signal_engine.common.timeutils import IST

        day = datetime.now(IST).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        start = datetime.combine(day.date(), trigger.TPO_WINDOWS["B"][0])
        rows = [(500, 490, 495), (505, 494, 500), (510, 498, 506), (508, 500, 504),
                (507, 501, 503), (506, 502, 505)]
        bars = pd.DataFrame(
            [{"timestamp": pd.Timestamp(start + timedelta(minutes=5 * i)), "open": c,
              "high": h, "low": lo, "close": c, "volume": 1000}
             for i, (h, lo, c) in enumerate(rows)]
        )
        frame = pd.DataFrame({"symbol": ["TCS"], "price": [505.0], "tail_tpo": ["buy:B"]})
        queued = []
        for minute in (16, 17, 18, 19, 20, 21):
            now = day.replace(hour=10, minute=minute, second=10)
            if minute == 18:
                market["bars"]["TCS"] = bars  # OpenAlgo history comes back at 10:18
            queued.append(tail_watch.emit(frame, day.replace(hour=10, minute=16), now))
        assert queued == [0, 0, 1, 0, 0, 0]
        assert market["calls"] == 3  # 10:16, 10:17 deferred; 10:18 decided; then no more
        today = day.strftime("%Y-%m-%d")
        assert alerts.tail_decided_today("TCS", today)
        assert poller._tail_still_pending(frame, "B", today) is False
