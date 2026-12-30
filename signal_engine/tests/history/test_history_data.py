"""History loader/backfill guards ported from the removed backtest suite.

Covers history/data.py `_freq` and `from_historify` end-date semantics, and the
history/backfill.py dead-token fail-fast guard.
"""

from __future__ import annotations

import datetime as dt

import duckdb
import numpy as np
import pandas as pd
import pytest

from signal_engine.history import data

IST = "Asia/Kolkata"
DAY0 = int(pd.Timestamp("2025-01-01 09:15", tz=IST).timestamp())


def _db(path, extra_rows=()):
    con = duckdb.connect(str(path))
    try:
        con.execute(
            "CREATE TABLE market_data (symbol VARCHAR, interval VARCHAR, timestamp BIGINT, "
            "open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume BIGINT)"
        )
        rows = []
        for d in range(3):
            for m in range(10):
                rows.append(("AAA", "1m", DAY0 + d * 86400 + m * 60, 100.0, 101.0, 99.0, 100.0, 5))
        # BAD: every bar is outside session hours, so cleaning empties it
        for m in range(10):
            rows.append(("BAD", "1m", DAY0 - 6 * 3600 + m * 60, 100.0, 101.0, 99.0, 100.0, 5))
        rows.extend(extra_rows)
        con.executemany("INSERT INTO market_data VALUES (?,?,?,?,?,?,?,?)", rows)
    finally:
        con.close()


def test_intraday_end_date_is_inclusive(tmp_path):
    db = tmp_path / "h.duckdb"
    _db(db)
    out = data.from_historify(symbols=["AAA"], interval="1m", end="2025-01-02",
                              min_sessions=1, db_path=db)
    days = sorted(set(out["AAA"].index.date))
    assert days == [dt.date(2025, 1, 1), dt.date(2025, 1, 2)]


def test_intraday_end_with_time_part_does_not_reach_next_session(tmp_path):
    db = tmp_path / "h.duckdb"
    _db(db)
    out = data.from_historify(symbols=["AAA"], interval="1m", end="2025-01-02 23:59:59",
                              min_sessions=1, db_path=db)
    assert sorted(set(out["AAA"].index.date)) == [dt.date(2025, 1, 1), dt.date(2025, 1, 2)]


class TestIntervalAliases:
    """pandas reads "5m" as five MONTHS. Resampling with the CLI's own interval string
    therefore produced a handful of monthly bars and every downstream number silently
    described a different thing."""

    @pytest.mark.parametrize("alias,expected", [
        ("1m", "1min"), ("5m", "5min"), ("15m", "15min"), ("30m", "30min"),
        ("1h", "1h"), ("1d", "1D"),
    ])
    def test_minute_aliases_never_mean_months(self, alias, expected):
        assert data._freq(alias) == expected

    def test_resampling_a_session_with_the_alias_yields_intraday_bars(self):
        idx = pd.date_range("2026-06-04 09:15", periods=375, freq="1min", tz=IST)
        s = pd.Series(np.arange(375.0), index=idx)
        assert len(s.resample(data._freq("5m")).last()) == 75

    def test_an_unsupported_interval_is_refused_not_guessed(self):
        with pytest.raises(ValueError):
            data._freq("fortnightly")


class TestDeadTokenFailsFast:
    """A dead session token makes every remaining chunk look exactly like a real
    data gap - three consecutive all-zero symbols is the signature that catches
    that before it burns 30+ minutes silently doing nothing (see docs/PRD.md 2026-09-14)."""

    def test_three_consecutive_zero_symbols_raises(self, monkeypatch):
        from signal_engine.history import backfill

        monkeypatch.setattr(backfill, "_broker_session",
                            lambda db_path="": ("tok", None, "angel"))

        def fake_get_history(*a, **kw):
            return True, {"data": []}, 200   # every chunk: no data, every time

        monkeypatch.setattr(
            "services.history_service.get_history_with_auth", fake_get_history)
        with pytest.raises(RuntimeError, match="dead/expired session token"):
            backfill.backfill(["A", "B", "C", "D"], "2024-01-01", "2024-02-01",
                              session=("tok", None, "angel"))

    def test_two_zero_symbols_then_a_real_one_does_not_raise(self, monkeypatch):
        from signal_engine.history import backfill

        calls = {"n": 0}

        def fake_get_history(auth, feed, broker, sym, exchange, interval, c0, c1):
            calls["n"] += 1
            if sym == "C":
                return True, {"data": [{"timestamp": 1704067200, "open": 100,
                                        "high": 101, "low": 99, "close": 100,
                                        "volume": 10}]}, 200
            return True, {"data": []}, 200

        monkeypatch.setattr(
            "services.history_service.get_history_with_auth", fake_get_history)
        monkeypatch.setattr(
            "database.historify_db.upsert_market_data", lambda *a, **kw: 1)
        results = backfill.backfill(["A", "B", "C", "D"], "2024-01-01", "2024-01-05",
                                    session=("tok", None, "angel"))
        assert len(results) == 4   # completed without raising
        assert results[2].stored > 0
