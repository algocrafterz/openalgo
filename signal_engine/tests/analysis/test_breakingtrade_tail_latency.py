"""Entry latency of the BREAKINGTRADE-TAIL bursts, replayed from the 2026-12-30 raw replies.

The vendor refreshes its rows progressively, so the table's first row (its captured_at) is no
guide to the rest. Observed on 2026-12-30 (fixtures/breakingtrade_tail_2026_12_30.json, built from
signal_engine/data/breakingtrade_raw/2026-12-30):

  B 10:17  first row 10:16, 224 of 235 rows still 10:14   -> was declared settled, B tails late
  D 11:17  first row 11:16, 224 of 235 rows still 11:14   -> same; D tails skipped as late
  E 11:47  first row 11:44, 228 of 235 rows at 11:46      -> read as stale, deferred, ~115 s lost
  C 10:47  first row 10:46, 230 of 235 rows at 10:46      -> clean

These tests check the per-row freshness, the settled rule, the concurrent bars and quote checks,
the quote retry, and the sub-minute burst cadence. Prices are fixed (505) so the price band never
interferes; bars are one synthetic TPO (high 510, low 490, close 505) for every symbol.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

import signal_engine.tests.engine.test_breakingtrade_tail as _tail
from signal_engine.common import config as se_config
from signal_engine.common import latency_config
from signal_engine.analysis.breakingtrade import __main__ as poller
from signal_engine.analysis.breakingtrade import alerts, eod_summary, table_freshness, tail_watch
from signal_engine.analysis.breakingtrade.extractor import parse_tail_tpo
from signal_engine.tests.engine.test_breakingtrade_tail import B_ROWS, DAY, _bars, _rows, at

isolated = _tail.isolated
market = _tail.market

_FIXTURE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "fixtures",
    "breakingtrade_tail_2026_12_30.json",
)
with open(_FIXTURE, encoding="utf-8") as _fh:
    _TABLES = json.load(_fh)


def _cfg(**changes):
    base = dict(
        tail_settled_min_fresh_share=0.90,
        tail_burst_hard_timeout_minutes=7,
        tail_burst_interval_seconds=20,
        tail_check_concurrency=6,
        tail_quote_attempts=3,
        tail_quote_retry_seconds=0.0,
        trading_mode_cache_seconds=3.0,
    )
    base.update(changes)
    return latency_config.LatencyConfig(**base)


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    monkeypatch.setattr(latency_config, "get", lambda: _cfg())
    monkeypatch.setattr(poller, "_latency", lambda: _cfg())


def table(name: str, only: str | None = None) -> pd.DataFrame:
    """The 235-row table of one 2026-12-30 reply, on today's date: symbol, price, tail_tpo,
    raw_time. First row, row-time histogram and every tail row are the recorded ones.
    `only` keeps just the tails whose first B-E letter is that letter (the other tails of the
    day sit in the same replies; they are not what a test about one burst is counting)."""
    spec = _TABLES[name]
    if only is not None:
        spec = dict(spec)
        spec["tails"] = [
            t for t in spec["tails"]
            if (p := tail_watch.first_tail(parse_tail_tpo(t[2]))) is not None and p.letter == only
        ]
        spec["times"] = dict(_TABLES[name]["times"])
    stamp = lambda hhmm: f"{DAY:%Y-%m-%d} {hhmm} IST"  # noqa: E731
    first_symbol, first_time = spec["first_row"]
    rows = [(first_symbol, first_time, "")]
    left = dict(spec["times"])
    left[first_time] -= 1
    for symbol, hhmm, tail in spec["tails"]:
        if symbol == first_symbol:
            rows[0] = (symbol, hhmm, tail)
            continue
        rows.append((symbol, hhmm, tail))
        left[hhmm] -= 1
    for hhmm, count in left.items():
        rows.extend((f"F{hhmm.replace(':', '')}{i:03d}", hhmm, "") for i in range(count))
    assert len(rows) == spec["rows"] == 235
    return pd.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "price": [505.0] * len(rows),
            "tail_tpo": [r[2] for r in rows],
            "raw_time": [stamp(r[1]) for r in rows],
        }
    )


def first_row_time(frame):
    return table_freshness.parse_row_time(frame["raw_time"].iloc[0])


def tail_symbols(frame, letter):
    out = []
    for symbol, cell in zip(frame["symbol"], frame["tail_tpo"], strict=True):
        pick = tail_watch.first_tail(parse_tail_tpo(cell))
        if pick is not None and pick.letter == letter:
            out.append(symbol)
    return out


def arm(market, frame, ltp=506.0):
    """Bars and a quote for every symbol with an in-scope first tail."""
    for symbol, cell in zip(frame["symbol"], frame["tail_tpo"], strict=True):
        pick = tail_watch.first_tail(parse_tail_tpo(cell))
        if pick is not None:
            market["bars"][symbol] = _bars(pick.letter, B_ROWS)
            market["ltp"][symbol] = ltp


def queued_symbols():
    return {r[1] for r in _rows() if r[0] == "trade_signal_tail"} if _rows() else set()


class TestRowFreshness:
    @pytest.mark.parametrize(
        "name,close,fresh_rows",
        [("B_1017", (10, 15), 11), ("D_1117", (11, 15), 11), ("E_1147", (11, 45), 229)],
    )
    def test_the_first_row_is_not_the_table(self, name, close, fresh_rows):
        frame = table(name)
        end = at(*close)
        share = table_freshness.fresh_share(frame, end)
        assert share == pytest.approx(fresh_rows / 235)
        assert table_freshness.table_past(frame, end, first_row_time(frame), 0.90) is (
            fresh_rows > 200
        )

    def test_b_and_d_first_row_is_past_the_close_but_the_table_is_not(self):
        for name, close in (("B_1017", (10, 15)), ("D_1117", (11, 15))):
            frame = table(name)
            assert first_row_time(frame) >= at(*close)
            assert not table_freshness.table_past(frame, at(*close), first_row_time(frame), 0.90)

    def test_e_first_row_is_before_the_close_but_the_table_is_past_it(self):
        frame = table("E_1147", "E")
        assert first_row_time(frame) < at(11, 45)
        assert table_freshness.table_past(frame, at(11, 45), first_row_time(frame), 0.90)

    def test_bulk_time_is_where_most_rows_are(self):
        assert table_freshness.bulk_time(table("B_1017")) == at(10, 14)
        assert table_freshness.bulk_time(table("E_1147", "E")) == at(11, 46)

    def test_no_row_times_falls_back_to_the_table_stamp(self):
        frame = table("E_1147", "E").drop(columns=["raw_time"])
        assert table_freshness.fresh_share(frame, at(11, 45)) is None
        assert table_freshness.table_past(frame, at(11, 45), at(11, 46), 0.90)
        assert not table_freshness.table_past(frame, at(11, 45), at(11, 44), 0.90)


class TestSettledRule:
    @pytest.fixture(autouse=True)
    def _nothing_pending(self, monkeypatch):
        monkeypatch.setattr(poller, "_tail_still_pending", lambda frame, letter, day: False)

    @pytest.mark.parametrize(
        "name,now,letter",
        [("B_1017", at(10, 17, 20), "B"), ("D_1117", at(11, 17, 10), "D")],
    )
    def test_first_row_new_but_most_rows_stale_is_not_settled(self, name, now, letter):
        frame = table(name)
        done = set()
        poller._note_tail_progress((first_row_time(frame), frame), done, now)
        assert letter not in done

    def test_first_row_stale_but_rows_fresh_is_settled(self):
        frame = table("E_1147", "E")
        done = set()
        poller._note_tail_progress((first_row_time(frame), frame), done, at(11, 47, 19))
        assert "E" in done

    def test_the_full_b_and_d_tables_settle_their_letters(self):
        done = set()
        poller._note_tail_progress((first_row_time(table("B_1020", "B")), table("B_1020", "B")), done, at(10, 20, 9))
        assert "B" in done
        poller._note_tail_progress((first_row_time(table("D_1131", "D")), table("D_1131", "D")), done, at(11, 18))
        assert "D" in done

    def test_an_undecided_tail_keeps_a_fresh_table_open(self, monkeypatch):
        monkeypatch.setattr(poller, "_tail_still_pending", lambda frame, letter, day: letter == "E")
        frame = table("E_1147", "E")
        done = set()
        poller._note_tail_progress((first_row_time(frame), frame), done, at(11, 47, 19))
        assert "E" not in done


class TestEmitReplay:
    def test_b_stale_rows_with_tails_are_deferred_not_consumed_then_queued_when_fresh(self, market):
        # The 10:20 table's B tail rows, as they would have looked at 10:17: the first row
        # at the new stamp, the tail rows still on 10:14.
        fresh = table("B_1020", "B")
        stale = fresh.copy()
        stale["raw_time"] = [fresh["raw_time"].iloc[0]] + [
            f"{DAY:%Y-%m-%d} 10:14 IST"
        ] * (len(fresh) - 1)
        arm(market, fresh)
        symbols = tail_symbols(fresh, "B")
        assert len(symbols) == 30
        assert tail_watch.emit(stale, first_row_time(stale), at(10, 17, 20)) == 0
        assert [r[0] for r in _rows()].count("tail_deferred") == 30
        assert market["bar_calls"] == []  # nothing was fetched for a stale row
        # Nothing was consumed: the very next fresh poll queues every one.
        assert tail_watch.emit(fresh, first_row_time(fresh), at(10, 18, 5)) == 30
        assert len(market["bar_calls"]) == 30

    def test_e_first_row_stale_rows_fresh_is_queued_at_once(self, market):
        frame = table("E_1147", "E")
        arm(market, frame)
        assert first_row_time(frame) < at(11, 45)
        sent = tail_watch.emit(frame, first_row_time(frame), at(11, 47, 19))
        assert sent == 7
        assert [r[0] for r in _rows()] == ["trade_signal_tail"] * 7  # no deferral row at all

    def test_c_clean_burst_is_unchanged(self, market):
        frame = table("C_1047", "C")
        arm(market, frame)
        sent = tail_watch.emit(frame, first_row_time(frame), at(10, 46, 30))
        assert sent == 9
        assert {r[1] for r in _rows()} == set(tail_symbols(frame, "C"))

    def test_d_tails_seen_within_eight_minutes_are_queued_not_skipped(self, market):
        frame = table("D_1131", "D")
        arm(market, frame)
        letter_d = tail_symbols(frame, "D")
        assert len(letter_d) == 5
        assert tail_watch.emit(frame, first_row_time(frame), at(11, 19)) == 5
        assert not [r for r in _rows() if r[0] == "tail_skip"]

    def test_d_tails_first_seen_sixteen_minutes_late_are_still_skipped(self, market):
        frame = table("D_1131", "D")
        arm(market, frame)
        assert tail_watch.emit(frame, first_row_time(frame), at(11, 31)) == 0
        skips = [r for r in _rows() if r[0] == "tail_skip"]
        assert len(skips) == 5 and all("late" in r[5] for r in skips)

    def test_one_trade_per_symbol_per_day(self, market):
        frame = table("E_1147", "E")
        arm(market, frame)
        assert tail_watch.emit(frame, first_row_time(frame), at(11, 47, 19)) == 7
        assert tail_watch.emit(frame, first_row_time(frame), at(11, 47, 40)) == 0
        assert len(queued_symbols()) == 7

    def test_a_frame_without_row_times_still_uses_the_table_stamp(self, market):
        frame = table("E_1147", "E").drop(columns=["raw_time"])
        arm(market, frame)
        assert tail_watch.emit(frame, at(11, 44), at(11, 47)) == 0  # stamp before the close
        assert tail_watch.emit(frame, at(11, 46), at(11, 47, 30)) == 7


class TestConcurrentChecks:
    def _instrument(self, monkeypatch, delay=0.05):
        state = SimpleNamespace(active=0, peak=0, lock=threading.Lock())

        def fetch_ltp(symbol, exchange="NSE"):
            with state.lock:
                state.active += 1
                state.peak = max(state.peak, state.active)
            time.sleep(delay)
            with state.lock:
                state.active -= 1
            return 506.0

        monkeypatch.setattr(eod_summary, "fetch_ltp", fetch_ltp)
        return state

    def test_a_30_symbol_burst_runs_in_parallel_and_stays_bounded(self, market, monkeypatch):
        frame = table("B_1020", "B")
        arm(market, frame)
        state = self._instrument(monkeypatch, delay=0.1)
        monkeypatch.setattr(latency_config, "get", lambda: _cfg(tail_check_concurrency=4))
        started = time.monotonic()
        assert tail_watch.emit(frame, first_row_time(frame), at(10, 20, 9)) == 30
        elapsed = time.monotonic() - started
        assert 2 <= state.peak <= 4
        assert elapsed < 30 * 0.1 * 0.6  # a serial pass costs 3 s of quote waits alone

    def test_concurrency_one_is_the_old_serial_path(self, market, monkeypatch):
        frame = table("C_1047", "C")
        arm(market, frame)
        state = self._instrument(monkeypatch, delay=0.01)
        monkeypatch.setattr(latency_config, "get", lambda: _cfg(tail_check_concurrency=1))
        assert tail_watch.emit(frame, first_row_time(frame), at(10, 46, 30)) == 9
        assert state.peak == 1

    def test_queue_order_follows_the_table_order(self, market):
        frame = table("B_1020", "B")
        arm(market, frame)
        tail_watch.emit(frame, first_row_time(frame), at(10, 20, 9))
        queued = [r[1] for r in _rows() if r[0] == "trade_signal_tail"]
        assert queued == tail_symbols(frame, "B")


class TestQuoteRetry:
    def _frame(self):
        return table("E_1147", "E")

    def test_a_missing_quote_is_asked_again_inside_the_same_poll(self, market, monkeypatch):
        frame = self._frame()
        arm(market, frame)
        calls = {}

        def flaky(symbol, exchange="NSE"):
            calls[symbol] = calls.get(symbol, 0) + 1
            return None if calls[symbol] < 3 else 506.0

        monkeypatch.setattr(eod_summary, "fetch_ltp", flaky)
        assert tail_watch.emit(frame, first_row_time(frame), at(11, 47)) == 7
        assert set(calls.values()) == {3}

    def test_no_quote_after_all_attempts_defers_and_the_next_poll_queues(self, market, monkeypatch):
        frame = self._frame()
        arm(market, frame, ltp=None)
        assert tail_watch.emit(frame, first_row_time(frame), at(11, 47)) == 0
        kinds = [r[0] for r in _rows()]
        assert kinds.count("tail_deferred") == 7 and "tail_skip" not in kinds
        assert not alerts.tail_decided_today("HAL", f"{DAY:%Y-%m-%d}")  # not consumed
        arm(market, frame, ltp=506.0)
        assert tail_watch.emit(frame, first_row_time(frame), at(11, 48)) == 7

    def test_a_stop_check_failure_never_asks_for_a_quote(self, market, monkeypatch):
        frame = self._frame()
        arm(market, frame)
        for symbol in tail_symbols(frame, "E"):
            market["bars"][symbol] = _bars("E", [(500, 500, 500)] * 7)  # zero risk
        asked = []
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda s, exchange="NSE": asked.append(s))
        assert tail_watch.emit(frame, first_row_time(frame), at(11, 47)) == 0
        assert asked == []
        assert [r[0] for r in _rows()].count("tail_skip") == 7


class TestBurstCadence:
    def test_burst_polls_every_interval_inside_the_minute(self):
        last = {}
        polled = []
        start = at(10, 47, 5)
        for i in range(9):  # 10:47:05 .. 10:49:45 on a 20 s clock
            now = start + timedelta(seconds=20 * i)
            due = poller._due_tail_burst(now, last, set())
            if due is not None:
                last[due[0]] = now
                polled.append(f"{now:%H:%M:%S}")
        assert polled == ["10:47:05", "10:47:25", "10:47:45", "10:48:05", "10:48:25", "10:48:45",
                          "10:49:05", "10:49:25", "10:49:45"]

    def test_no_second_poll_before_the_interval(self):
        last = {at(10, 47): at(10, 47, 5)}
        assert poller._due_tail_burst(at(10, 47, 15), last, set()) is None
        assert poller._due_tail_burst(at(10, 47, 25), last, set()) == (at(10, 47), "C")

    def test_a_settled_letter_is_not_polled(self):
        assert poller._due_tail_burst(at(10, 47, 5), {}, {"C"}) is None

    def test_the_window_runs_to_the_hard_timeout_and_no_further(self):
        marks = poller._tail_burst_marks(DAY.date())
        c_minutes = [f"{m:%H:%M}" for m, letter in marks if letter == "C"]
        assert c_minutes == ["10:47", "10:48", "10:49", "10:50", "10:51", "10:52"]  # 10:46 regular
        b_minutes = [f"{m:%H:%M}" for m, letter in marks if letter == "B"]
        assert b_minutes[-1] == "10:22" and "10:20" not in b_minutes

    def test_the_hard_timeout_is_inside_the_late_window(self):
        assert _cfg().tail_burst_hard_timeout_minutes < tail_watch.TAIL_MAX_DELAY_MIN

    def test_the_tail_still_in_time_at_the_last_burst_poll(self, market):
        # The last burst poll of B is at 10:22:xx, 7 minutes after the close: still accepted.
        frame = table("B_1020", "B")
        arm(market, frame)
        assert tail_watch.emit(frame, first_row_time(frame), at(10, 22, 50)) == 30


class _Snap:
    kind = "market_profile"

    def __init__(self, frame):
        self.captured_at = first_row_time(frame)
        self.frame = frame


class _Session:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.api_note = None

    def fetch_api_only(self, scanner="market_profile"):
        return self.snapshot


class TestBurstPollStamp:
    @pytest.fixture
    def env(self, monkeypatch, tmp_path):
        from signal_engine.analysis.breakingtrade import store

        monkeypatch.setattr(store, "_DB_PATH", str(tmp_path / "breakingtrade.db"))
        store._connect().close()
        emitted = []
        monkeypatch.setattr(
            tail_watch, "emit", lambda frame, captured_at, now: emitted.append(captured_at) or 0
        )
        return SimpleNamespace(store=store, emitted=emitted)

    def test_e_table_with_a_stale_first_row_is_stored_under_its_real_time(self, env, monkeypatch):
        monkeypatch.setattr(poller, "_ist_now", lambda: at(11, 47, 19))
        monkeypatch.setattr(poller, "_stored_polls", lambda day: {"11:44"})
        saved = []
        monkeypatch.setattr(env.store, "save_snapshot", lambda snap: saved.append(snap.captured_at))
        monkeypatch.setattr(env.store, "is_duplicate_of_last", lambda snap: False)
        seen, stored, note = poller._tail_burst_poll(_Session(_Snap(table("E_1147", "E"))))
        assert "already stored" not in note and stored == "11:46"
        assert saved == [at(11, 46)]
        assert seen[0] == at(11, 44) and env.emitted == [at(11, 44)]  # tail_watch: first-row stamp

    def test_b_table_with_a_new_first_row_is_not_taken_for_the_stored_one(self, env, monkeypatch):
        monkeypatch.setattr(poller, "_ist_now", lambda: at(10, 17, 20))
        monkeypatch.setattr(poller, "_stored_polls", lambda day: {"10:14"})
        seen, stored, note = poller._tail_burst_poll(_Session(_Snap(table("B_1017"))))
        assert "10:14" in note and "already stored" in note  # the bulk of the table IS 10:14
        assert stored is None


class TestLatencyConfig:
    def test_the_shipped_config_loads(self, monkeypatch):
        monkeypatch.undo()
        monkeypatch.setattr(latency_config, "_loaded", None)
        loaded = latency_config.get()
        assert loaded.tail_burst_hard_timeout_minutes < tail_watch.TAIL_MAX_DELAY_MIN
        assert 0 < loaded.tail_settled_min_fresh_share <= 1

    def _raw(self, **changes):
        section = {
            "tail_settled_min_fresh_share": 0.9,
            "tail_burst_hard_timeout_minutes": 7,
            "tail_burst_interval_seconds": 20,
            "tail_check_concurrency": 6,
            "tail_quote_attempts": 3,
            "tail_quote_retry_seconds": 0.5,
            "trading_mode_cache_seconds": 3.0,
        }
        section.update(changes)
        return {latency_config.SECTION: section}

    def test_a_good_section_parses(self):
        assert latency_config.parse(self._raw()).tail_check_concurrency == 6

    def test_a_missing_section_is_an_error(self):
        with pytest.raises(se_config.ConfigError, match="breakingtrade_latency"):
            latency_config.parse({})

    @pytest.mark.parametrize(
        "key",
        ["tail_settled_min_fresh_share", "tail_burst_hard_timeout_minutes",
         "tail_burst_interval_seconds", "tail_check_concurrency", "tail_quote_attempts",
         "tail_quote_retry_seconds", "trading_mode_cache_seconds"],
    )
    def test_each_missing_key_is_named(self, key):
        raw = self._raw()
        del raw[latency_config.SECTION][key]
        with pytest.raises(se_config.ConfigError, match=key):
            latency_config.parse(raw)

    @pytest.mark.parametrize(
        "changes",
        [
            {"tail_settled_min_fresh_share": 0},
            {"tail_settled_min_fresh_share": 1.5},
            {"tail_burst_hard_timeout_minutes": 8},
            {"tail_burst_hard_timeout_minutes": 0},
            {"tail_burst_interval_seconds": 2},
            {"tail_check_concurrency": 0},
            {"tail_quote_attempts": 0},
            {"tail_quote_retry_seconds": -1},
            {"trading_mode_cache_seconds": -1},
            {"tail_check_concurrency": True},
            {"tail_check_concurrency": "6"},
            {"tail_check_concurrency": 2.5},
        ],
    )
    def test_invalid_values_are_refused(self, changes):
        with pytest.raises(se_config.ConfigError):
            latency_config.parse(self._raw(**changes))
