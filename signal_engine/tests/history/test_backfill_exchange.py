"""--exchange routes a seed to NSE_INDEX; extend keeps each stored symbol's own exchange."""
import datetime as dt

import pandas as pd

from signal_engine.history import backfill as bf


def test_cli_exchange_default_is_nse(monkeypatch):
    seen = {}
    monkeypatch.setattr(bf, "backfill", lambda syms, start, end=None, **k: seen.update(k) or [])
    monkeypatch.setattr("sys.argv", ["backfill", "--symbols", "sbin", "--start", "2026-01-01"])
    bf.main()
    assert seen["exchange"] == "NSE"


def test_cli_exchange_nse_index(monkeypatch):
    seen = {}
    monkeypatch.setattr(bf, "backfill", lambda syms, start, end=None, **k: seen.update(k, syms=syms) or [])
    monkeypatch.setattr("sys.argv", ["backfill", "--symbols", "banknifty,niftyit", "--start",
                                     "2026-05-11", "--exchange", "nse_index"])
    bf.main()
    assert seen["exchange"] == "NSE_INDEX" and seen["syms"] == ["BANKNIFTY", "NIFTYIT"]


def test_extend_carries_index_symbols_with_their_exchange(monkeypatch):
    today = pd.Timestamp.now(tz="Asia/Kolkata").normalize().date()
    cov = pd.DataFrame([
        {"symbol": "SBIN", "exchange": "NSE", "bars": 1, "first": today,
         "last": today, "stale_days": 0},
        {"symbol": "BANKNIFTY", "exchange": "NSE_INDEX", "bars": 1, "first": today,
         "last": today - dt.timedelta(days=5), "stale_days": 5}])
    calls = []
    monkeypatch.setattr(bf, "coverage", lambda *a, **k: cov)
    monkeypatch.setattr(bf, "backfill",
                        lambda syms, start, **k: calls.append((syms[0], k["exchange"])) or [])
    bf.extend_existing("1m")
    assert calls == [("BANKNIFTY", "NSE_INDEX")]
