"""Staged TP / runner-SL trailing for BreakingTrade (tp_watch.py) - the highest-risk module in
this feature, since a wrong ExitQtyPct directly mis-sizes a real partial exit. The quantity
math is tested independently of the polling logic for that reason.
"""

import sqlite3
from datetime import datetime

import pytest

from signal_engine.intake import parser
from signal_engine.analysis.breakingtrade import alerts, eod_summary, store, tp_watch


@pytest.fixture(autouse=True)
def isolated_dbs(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_DB_PATH", str(tmp_path / "breakingtrade.db"))
    monkeypatch.setattr("signal_engine.analysis.breakingtrade.flip_watch._TRADES_DB",
                         str(tmp_path / "trades.db"))
    # TP exits reach the engine through the database outbox, never Telegram: send() must not be
    # called at all. _last_level_hit counts a pending outbox row as already sent.
    def _no_telegram(*args, **kwargs):
        raise AssertionError("tp_watch must not post to Telegram")

    monkeypatch.setattr(alerts, "send", _no_telegram)
    monkeypatch.setattr(alerts, "_current_phase", lambda: "analyze")


def _make_trades_db(path, rows):
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy TEXT, direction TEXT, symbol TEXT,
            entry REAL, sl REAL, tp REAL, status TEXT, executed_at TEXT
        )
        """
    )
    conn.executemany(
        "INSERT INTO trades (strategy, direction, symbol, entry, sl, tp, status, executed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()


def _open_long(symbol="TCS", entry=2283.1, sl=2270.0, tp1=2296.1, executed_at="2026-09-07 09:55:04"):
    """tp1 = entry + 1.0 * (entry - sl), i.e. R = 13.1, matching trigger.stop_level()'s
    relationship between entry/sl/TP1."""
    from signal_engine.analysis.breakingtrade import flip_watch

    _make_trades_db(
        flip_watch._TRADES_DB,
        [("BREAKINGTRADE", "LONG", symbol, entry, sl, tp1, "SUCCESS", executed_at)],
    )
    return entry, sl, tp1


def _open_both_strategies_long(
    symbol="TCS", entry=2283.1, sl=2270.0, tp1=2296.1, executed_at="2026-09-07 09:55:04",
):
    """Same symbol, same entry/sl/tp1, open under BOTH strategies at once - the real
    2026-09-23 BANDHANBNK scenario this whole fix exists for."""
    from signal_engine.analysis.breakingtrade import flip_watch

    _make_trades_db(
        flip_watch._TRADES_DB,
        [
            ("BREAKINGTRADE", "LONG", symbol, entry, sl, tp1, "SUCCESS", executed_at),
            ("BREAKINGTRADE-WATCHLIST", "LONG", symbol, entry, sl, tp1, "SUCCESS", executed_at),
        ],
    )
    return entry, sl, tp1


class TestLevelSequence:
    def test_first_level_is_tp1(self):
        assert tp_watch._next_level(None) == "TP1"

    def test_progresses_through_the_sequence(self):
        assert tp_watch._next_level("TP1") == "TP1.5"
        assert tp_watch._next_level("TP1.5") == "TP2"

    def test_no_level_after_the_last_one(self):
        assert tp_watch._next_level("TP2") is None

    def test_unknown_level_returns_none_rather_than_crashing(self):
        assert tp_watch._next_level("TP99") is None


class TestExpectedPrice:
    def test_long_targets_ladder_upward_from_entry(self):
        entry, tp1 = 2283.1, 2296.1  # R = 13.0
        assert tp_watch._expected_price(entry, tp1, "TP1", "LONG") == pytest.approx(2296.1)
        assert tp_watch._expected_price(entry, tp1, "TP1.5", "LONG") == pytest.approx(2302.6)
        assert tp_watch._expected_price(entry, tp1, "TP2", "LONG") == pytest.approx(2309.1)

    def test_short_targets_ladder_downward_from_entry(self):
        entry, tp1 = 12694.0, 12656.5  # R = 37.5, short
        assert tp_watch._expected_price(entry, tp1, "TP1", "SHORT") == pytest.approx(12656.5)
        assert tp_watch._expected_price(entry, tp1, "TP2", "SHORT") == pytest.approx(12619.0)


class TestExitQtyPctConversion:
    """The math that actually sizes each partial exit. DEFAULT_SPLIT (0.50, 0.30, 0.20) means
    50%/30%/20% of the ORIGINAL position - verified by hand against what main.py's
    _resolve_exit_qty() does with each value (applies it to whatever REMAINS, not the original)."""

    def test_first_level_is_the_split_fraction_directly(self):
        # Nothing has been booked yet, so "% of remaining" == "% of original".
        assert tp_watch._exit_qty_pct_of_remaining(tp_watch.DEFAULT_SPLIT, 0) == pytest.approx(50.0)

    def test_second_level_is_rescaled_against_what_remains(self):
        # 30% of original, but only 50% of the position is still open (100 - 50 already exited)
        # -> 30/50 = 60% of what remains.
        assert tp_watch._exit_qty_pct_of_remaining(tp_watch.DEFAULT_SPLIT, 1) == pytest.approx(60.0)

    def test_final_level_always_closes_everything_left(self):
        # The literal 20% split value is irrelevant here - the last level must close 100% of
        # whatever remains, matching "no next TP level = full exit" everywhere else in main.py.
        assert tp_watch._exit_qty_pct_of_remaining(tp_watch.DEFAULT_SPLIT, 2) == pytest.approx(100.0)

    def test_a_50_50_split_halves_then_closes(self):
        split = (0.5, 0.5)
        assert tp_watch._exit_qty_pct_of_remaining(split, 0) == pytest.approx(50.0)
        assert tp_watch._exit_qty_pct_of_remaining(split, 1) == pytest.approx(100.0)

    def test_sequential_application_reconstructs_the_original_split(self):
        """End-to-end proof: applying each converted ExitQtyPct in turn, against a shrinking
        remainder exactly like main.py does, must reproduce DEFAULT_SPLIT's original fractions."""
        remaining = 1.0
        exited_fractions = []
        for i in range(len(tp_watch.DEFAULT_SPLIT)):
            pct = tp_watch._exit_qty_pct_of_remaining(tp_watch.DEFAULT_SPLIT, i) / 100.0
            exited_now = remaining * pct
            exited_fractions.append(exited_now)
            remaining -= exited_now
        assert exited_fractions == pytest.approx(list(tp_watch.DEFAULT_SPLIT))
        assert remaining == pytest.approx(0.0)


class TestLastLevelHit:
    def test_no_alerts_means_no_level_hit_yet(self):
        assert tp_watch._last_level_hit("TCS", "2026-09-07 09:55:04", "BREAKINGTRADE") is None

    def test_returns_the_highest_level_recorded(self):
        tp_watch._send_tp_hit("TCS", "LONG", 2296.1, "TP1", 50.0, "BREAKINGTRADE", "trade_signal")
        tp_watch._send_tp_hit("TCS", "LONG", 2302.6, "TP1.5", 60.0, "BREAKINGTRADE", "trade_signal")
        assert tp_watch._last_level_hit("TCS", "2026-09-07 09:55:04", "BREAKINGTRADE") == "TP1.5"


class TestCheck:
    def test_no_open_positions_sends_nothing(self):
        assert tp_watch.check(datetime(2026, 9, 7, 10, 25)) == 0

    def test_price_below_tp1_sends_nothing(self, monkeypatch):
        _open_long()
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": 2290.0)
        assert tp_watch.check(datetime(2026, 9, 7, 10, 25)) == 0

    def test_tp1_reached_sends_one_exit_at_50_percent(self, monkeypatch):
        entry, sl, tp1 = _open_long()
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": tp1)

        sent = tp_watch.check(datetime(2026, 9, 7, 10, 25))

        assert sent == 1
        with alerts._connect() as conn:
            message = conn.execute(
                "SELECT message FROM outbox WHERE kind = 'tp_hit'"
            ).fetchone()[0]
        assert "BREAKINGTRADE EXIT" in message
        assert "TPLevel: TP1" in message
        assert "ExitQtyPct: 50.0" in message

    def test_does_not_resend_tp1_once_already_hit(self, monkeypatch):
        entry, sl, tp1 = _open_long()
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": tp1)

        first = tp_watch.check(datetime(2026, 9, 7, 10, 25))
        second = tp_watch.check(datetime(2026, 9, 7, 10, 30))

        assert first == 1
        assert second == 0  # price is still only at TP1, TP1 already fired

    def test_progresses_to_tp1_5_on_a_later_poll(self, monkeypatch):
        entry, sl, tp1 = _open_long()
        r = tp1 - entry
        tp1_5_price = entry + 1.5 * r

        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": tp1)
        tp_watch.check(datetime(2026, 9, 7, 10, 25))

        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": tp1_5_price)
        sent = tp_watch.check(datetime(2026, 9, 7, 10, 40))

        assert sent == 1
        with alerts._connect() as conn:
            # rowid, not created_at - record() truncates to the second, and both check() calls
            # in this test can land in the same second, tying on created_at.
            message = conn.execute(
                "SELECT message FROM outbox WHERE kind = 'tp_hit' ORDER BY rowid DESC LIMIT 1"
            ).fetchone()[0]
        assert "TPLevel: TP1.5" in message
        assert "ExitQtyPct: 60.0" in message

    def test_missing_quote_sends_nothing(self, monkeypatch):
        _open_long()
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": None)
        assert tp_watch.check(datetime(2026, 9, 7, 10, 25)) == 0

    def test_a_queued_tp_hit_is_not_queued_again(self, monkeypatch):
        """A pending outbox row is the exit instruction: the next poll must not repeat it."""
        entry, sl, tp1 = _open_long()
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": tp1)

        first = tp_watch.check(datetime(2026, 9, 7, 10, 25))
        second = tp_watch.check(datetime(2026, 9, 7, 10, 30))

        assert (first, second) == (1, 0)

    @pytest.mark.parametrize("status", ["declined", "expired", "failed"])
    def test_a_refused_tp_hit_is_retried_not_silently_dropped(self, monkeypatch, status):
        """If the engine refused the exit (declined, expired, failed), it never became an exit:
        the next poll must queue it again, not treat the refused attempt as done."""
        entry, sl, tp1 = _open_long()
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": tp1)
        assert tp_watch.check(datetime(2026, 9, 7, 10, 25)) == 1
        with alerts._connect() as conn:
            conn.execute("UPDATE outbox SET engine_status = ? WHERE kind = 'tp_hit'", (status,))

        assert tp_watch.check(datetime(2026, 9, 7, 10, 30)) == 1
        with alerts._connect() as conn:
            rows = conn.execute(
                "SELECT engine_status FROM outbox WHERE kind = 'tp_hit' ORDER BY rowid"
            ).fetchall()
        assert rows == [(status,), ("pending",)]

    @pytest.mark.parametrize("status", ["claimed", "consumed", "unconfirmed"])
    def test_a_tp_hit_the_engine_has_or_may_have_acted_on_is_never_repeated(
        self, monkeypatch, status
    ):
        entry, sl, tp1 = _open_long()
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": tp1)
        assert tp_watch.check(datetime(2026, 9, 7, 10, 25)) == 1
        with alerts._connect() as conn:
            conn.execute("UPDATE outbox SET engine_status = ? WHERE kind = 'tp_hit'", (status,))

        assert tp_watch.check(datetime(2026, 9, 7, 10, 30)) == 0

    def test_short_position_fires_on_price_falling_to_target(self, monkeypatch):
        from signal_engine.analysis.breakingtrade import flip_watch

        _make_trades_db(
            flip_watch._TRADES_DB,
            [("BREAKINGTRADE", "SHORT", "MARUTI", 12694.0, 12750.0, 12656.5, "SUCCESS",
              "2026-09-07 09:20:50")],
        )
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": 12656.5)

        assert tp_watch.check(datetime(2026, 9, 7, 10, 25)) == 1


class TestBothStrategiesWatched:
    """2026-09-23: this module only ever watched BREAKINGTRADE - a BREAKINGTRADE-WATCHLIST
    position had no mechanism to ever report reaching its own stated TP. Fixed by watching
    both strategies, each on its own channel/kind and its own independent TP-ladder progress.
    """

    def test_a_watchlist_position_gets_its_own_tp_hit_alert(self, monkeypatch):
        from signal_engine.analysis.breakingtrade import flip_watch

        entry, sl, tp1 = 345.85, 341.20, 350.50
        _make_trades_db(
            flip_watch._TRADES_DB,
            [("BREAKINGTRADE-WATCHLIST", "LONG", "PFC", entry, sl, tp1, "SUCCESS",
              "2026-09-07 09:55:04")],
        )
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": tp1)

        sent = tp_watch.check(datetime(2026, 9, 7, 10, 25))

        assert sent == 1
        with alerts._connect() as conn:
            kind, strategy, message = conn.execute(
                "SELECT kind, strategy, message FROM outbox WHERE kind = 'tp_hit'"
            ).fetchone()
        assert strategy == "BREAKINGTRADE-WATCHLIST"
        assert "BREAKINGTRADE-WATCHLIST EXIT" in message

    def test_two_strategies_on_the_same_symbol_progress_independently(self, monkeypatch):
        """The real 2026-09-23 BANDHANBNK scenario: both strategies open on one symbol.
        Reaching TP1 must advance only the strategy that actually reached it."""
        entry, sl, tp1 = _open_both_strategies_long()
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": tp1)

        sent = tp_watch.check(datetime(2026, 9, 7, 10, 25))

        # Both positions are at TP1 simultaneously - one alert each, not one shared/deduped.
        assert sent == 2
        with alerts._connect() as conn:
            rows = conn.execute(
                "SELECT strategy, scan FROM outbox WHERE kind = 'tp_hit' ORDER BY strategy"
            ).fetchall()
        assert rows == [("BREAKINGTRADE", "TP1"), ("BREAKINGTRADE-WATCHLIST", "TP1")]

    def test_a_watchlist_exit_routes_to_the_watchlist_channel(self, monkeypatch):
        from signal_engine.analysis.breakingtrade import flip_watch

        entry, sl, tp1 = 345.85, 341.20, 350.50
        _make_trades_db(
            flip_watch._TRADES_DB,
            [("BREAKINGTRADE-WATCHLIST", "LONG", "PFC", entry, sl, tp1, "SUCCESS",
              "2026-09-07 09:55:04")],
        )
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": tp1)

        tp_watch.check(datetime(2026, 9, 7, 10, 25))

        with alerts._connect() as conn:
            rows = conn.execute(
                "SELECT engine_channel, engine_status FROM outbox WHERE kind = 'tp_hit'"
            ).fetchall()
        assert rows == [("intraday-breakingtrade-watchlist-analyze", "pending")]


class TestMessageParsesCorrectly:
    """The whole feature is worthless if the message this module sends can't actually be
    parsed by the engine - this is the integration seam with parser.py/models.py."""

    def test_tp_hit_message_parses_as_a_valid_exit_signal(self):
        message = "\n".join(
            [
                "BREAKINGTRADE EXIT",
                "Symbol: TCS",
                "Entry: 0.0",
                "SL: 0.0",
                "TP: 2296.1",
                "TPLevel: TP1",
                "ExitQtyPct: 50.0",
            ]
        )
        signal = parser.parse(message)
        assert signal is not None
        assert signal.symbol == "TCS"
        assert signal.tp_level == "TP1"
        assert signal.exit_qty_pct == pytest.approx(0.5)  # parser converts 0-100 -> 0.0-1.0

    def test_watchlist_tp_hit_message_parses_too(self):
        """The strategy name in the first line changes for BREAKINGTRADE-WATCHLIST -
        confirm the longer, hyphenated name doesn't trip up _parse_header()."""
        message = "\n".join(
            [
                "BREAKINGTRADE-WATCHLIST EXIT",
                "Symbol: PFC",
                "Entry: 0.0",
                "SL: 0.0",
                "TP: 350.5",
                "TPLevel: TP1",
                "ExitQtyPct: 50.0",
            ]
        )
        signal = parser.parse(message)
        assert signal is not None
        assert signal.strategy == "BREAKINGTRADE-WATCHLIST"
        assert signal.symbol == "PFC"
        assert signal.tp_level == "TP1"


def test_a_symbol_held_by_two_strategies_is_quoted_once_per_pass(tmp_path, monkeypatch):
    """BREAKINGTRADE and BREAKINGTRADE-RI often hold the same name. The quote comes from the
    broker data window shared with every other consumer, so one pass must ask once per symbol."""
    db = str(tmp_path / "trades.db")
    _make_trades_db(
        db,
        [
            ("BREAKINGTRADE", "LONG", "APOLLOHOSP", 8038.0, 8000.0, 8076.0, "SUCCESS",
             "2026-10-28 10:47:18"),
            ("BREAKINGTRADE-RI", "LONG", "APOLLOHOSP", 8035.5, 8000.0, 8071.0, "SUCCESS",
             "2026-10-28 10:50:11"),
        ],
    )
    monkeypatch.setattr("signal_engine.analysis.breakingtrade.flip_watch._TRADES_DB", db)
    calls = []
    monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol: calls.append(symbol) or 8040.0)

    tp_watch.check(datetime(2026, 10, 28, 11, 0, 0))

    assert calls == ["APOLLOHOSP"]


class _Response:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx

            raise httpx.HTTPStatusError(
                "error", request=None, response=self  # type: ignore[arg-type]
            )


class TestFetchLtpFeedFirst:
    """tp_watch quotes through fetch_ltp. It asks the platform to answer from its live feed when
    the last tick is fresh and from the broker otherwise. The price it gets back is the only
    thing the TP trigger reads, so the trigger logic does not depend on the source."""

    def test_the_request_asks_for_a_fresh_feed_price(self, monkeypatch):
        sent = []

        def fake_post(url, json, timeout):
            sent.append(json)
            return _Response(200, {"status": "success", "data": {"ltp": 101.5, "source": "feed"}})

        monkeypatch.setattr(eod_summary.httpx, "post", fake_post)
        assert eod_summary.fetch_ltp("TCS") == 101.5
        assert sent[0]["max_age_seconds"] == eod_summary.FEED_MAX_AGE_SECONDS == 2
        assert sent[0]["symbol"] == "TCS" and sent[0]["exchange"] == "NSE"

    def test_a_broker_shaped_answer_is_read_the_same_way(self, monkeypatch):
        monkeypatch.setattr(
            eod_summary.httpx,
            "post",
            lambda url, json, timeout: _Response(
                200, {"status": "success", "data": {"ltp": 77.0, "open": 70.0, "high": 80.0}}
            ),
        )
        assert eod_summary.fetch_ltp("TCS") == 77.0

    def test_a_server_without_the_option_is_asked_again_without_it(self, monkeypatch):
        sent = []

        def fake_post(url, json, timeout):
            sent.append(dict(json))
            if "max_age_seconds" in json:
                return _Response(400, {"status": "error", "message": {"max_age_seconds": ["Unknown"]}})
            return _Response(200, {"status": "success", "data": {"ltp": 55.0}})

        monkeypatch.setattr(eod_summary.httpx, "post", fake_post)
        assert eod_summary.fetch_ltp("TCS") == 55.0
        assert len(sent) == 2 and "max_age_seconds" not in sent[1]

    def test_a_server_error_is_one_call_and_none(self, monkeypatch):
        sent = []

        def fake_post(url, json, timeout):
            sent.append(json)
            return _Response(500, {"status": "error"})

        monkeypatch.setattr(eod_summary.httpx, "post", fake_post)
        assert eod_summary.fetch_ltp("TCS") is None
        assert len(sent) == 1

    @pytest.mark.parametrize("shape", ["feed", "broker"])
    def test_exits_are_identical_whichever_source_supplied_the_price(
        self, tmp_path, monkeypatch, shape
    ):
        """The same prices, answered by the feed or by the broker, send the same exit alert."""
        db = str(tmp_path / "trades.db")
        _make_trades_db(
            db,
            [
                ("BREAKINGTRADE", "LONG", "TCS", 2283.1, 2270.0, 2296.1, "SUCCESS",
                 "2026-10-28 10:00:00"),
            ],
        )
        monkeypatch.setattr("signal_engine.analysis.breakingtrade.flip_watch._TRADES_DB", db)
        prices = iter([2290.0, 2296.1, 2300.0])

        def fake_post(url, json, timeout):
            ltp = next(prices)
            data = {"ltp": ltp, "source": "feed"} if shape == "feed" else {"ltp": ltp, "open": 1.0}
            return _Response(200, {"status": "success", "data": data})

        monkeypatch.setattr(eod_summary.httpx, "post", fake_post)
        hits = [tp_watch.check(datetime(2026, 10, 28, 10, 30, 0)) for _ in range(3)]

        assert hits == [0, 1, 0]
        with alerts._connect() as conn:
            sent = [r[0] for r in conn.execute("SELECT message FROM outbox WHERE kind = 'tp_hit'")]
        assert sent == [
            "\n".join(
                [
                    "BREAKINGTRADE EXIT",
                    "Symbol: TCS",
                    "Entry: 0.0",
                    "SL: 0.0",
                    "TP: 2296.1",
                    "TPLevel: TP1",
                    "ExitQtyPct: 50.0",
                ]
            )
        ]


class TestTailSingleLevel:
    """BREAKINGTRADE-TAIL has one target (tp_levels.TP1 of its profile, 50% since 2026-12-30);
    RI and the others keep 3 levels."""

    def _open(self, strategy):
        from signal_engine.analysis.breakingtrade import flip_watch

        _make_trades_db(
            flip_watch._TRADES_DB,
            [(strategy, "LONG", "SBIN", 505.0, 490.0, 520.0, "SUCCESS", "2026-09-07 10:16:04")],
        )

    def test_tail_tp1_exits_half_the_position(self, monkeypatch):
        self._open("BREAKINGTRADE-TAIL")
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": 520.5)
        assert tp_watch.check(datetime(2026, 9, 7, 10, 40)) == 1
        with alerts._connect() as conn:
            kind, strategy, message, status, channel = conn.execute(
                "SELECT kind, strategy, message, engine_status, engine_channel FROM outbox"
            ).fetchone()
        assert (kind, strategy, status) == ("tp_hit", "BREAKINGTRADE-TAIL", "pending")
        assert channel == "intraday-breakingtrade-tail-analyze"
        assert "TPLevel: TP1" in message and "ExitQtyPct: 50.0" in message
        signal = parser.parse(message)
        assert signal.strategy == "BREAKINGTRADE-TAIL"
        assert signal.exit_qty_pct == 0.5

    def test_tail_tp1_fraction_one_exits_everything(self, monkeypatch):
        from signal_engine.common.config import settings

        profile = dict(settings.strategy_profiles["BREAKINGTRADE-TAIL"], tp_levels={"TP1": 1.0})
        monkeypatch.setitem(settings.strategy_profiles, "BREAKINGTRADE-TAIL", profile)
        self._open("BREAKINGTRADE-TAIL")
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": 520.5)
        assert tp_watch.check(datetime(2026, 9, 7, 10, 40)) == 1
        with alerts._connect() as conn:
            message = conn.execute("SELECT message FROM outbox").fetchone()[0]
        assert "ExitQtyPct: 100.0" in message

    @pytest.mark.parametrize("bad", [0.0, -0.5, 1.2])
    def test_tail_tp1_fraction_out_of_range_is_an_error(self, monkeypatch, bad):
        from signal_engine.common.config import settings

        profile = dict(settings.strategy_profiles["BREAKINGTRADE-TAIL"], tp_levels={"TP1": bad})
        monkeypatch.setitem(settings.strategy_profiles, "BREAKINGTRADE-TAIL", profile)
        with pytest.raises(ValueError, match="tp_levels.TP1"):
            tp_watch._levels_for("BREAKINGTRADE-TAIL")

    def test_no_tp1_5_after_the_tail_tp1(self, monkeypatch):
        self._open("BREAKINGTRADE-TAIL")
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": 540.0)
        assert tp_watch.check(datetime(2026, 9, 7, 10, 40)) == 1
        assert tp_watch.check(datetime(2026, 9, 7, 10, 41)) == 0

    def test_ri_still_takes_half_at_tp1(self, monkeypatch):
        self._open("BREAKINGTRADE-RI")
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": 520.5)
        assert tp_watch.check(datetime(2026, 9, 7, 10, 40)) == 1
        with alerts._connect() as conn:
            message = conn.execute("SELECT message FROM outbox").fetchone()[0]
        assert "ExitQtyPct: 50.0" in message

    def _profile(self, monkeypatch, **overrides):
        from signal_engine.common.config import settings

        profile = dict(settings.strategy_profiles["BREAKINGTRADE-TAIL"], **overrides)
        monkeypatch.setitem(settings.strategy_profiles, "BREAKINGTRADE-TAIL", profile)

    def _messages(self):
        with alerts._connect() as conn:
            return [r[0] for r in conn.execute("SELECT message FROM outbox ORDER BY rowid")]

    def test_switch_false_exits_everything_at_tp1(self, monkeypatch):
        self._profile(monkeypatch, multi_tp_enabled=False)
        self._open("BREAKINGTRADE-TAIL")
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": 520.5)
        assert tp_watch.check(datetime(2026, 9, 7, 10, 40)) == 1
        (message,) = self._messages()
        assert "TPLevel: TP1" in message and "ExitQtyPct: 100.0" in message
        assert tp_watch.check(datetime(2026, 9, 7, 10, 41)) == 0

    def test_tp2_off_by_default_nothing_after_tp1(self, monkeypatch):
        self._open("BREAKINGTRADE-TAIL")
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": 600.0)
        assert tp_watch.check(datetime(2026, 9, 7, 10, 40)) == 1
        assert tp_watch.check(datetime(2026, 9, 7, 10, 41)) == 0

    def test_tp2_closes_the_remainder_at_the_configured_multiple(self, monkeypatch):
        # entry 505, TP1 520 (R = 15); tp2_r 2.5 -> TP2 at 542.5
        self._profile(monkeypatch, tp2_r=2.5)
        self._open("BREAKINGTRADE-TAIL")
        prices = iter([520.5, 530.0, 542.5, 560.0])
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": next(prices))
        assert tp_watch.check(datetime(2026, 9, 7, 10, 40)) == 1  # TP1, 50%
        assert tp_watch.check(datetime(2026, 9, 7, 10, 41)) == 0  # 530 < 542.5
        assert tp_watch.check(datetime(2026, 9, 7, 10, 42)) == 1  # TP2, remainder
        assert tp_watch.check(datetime(2026, 9, 7, 10, 43)) == 0  # nothing after TP2
        first, second = self._messages()
        assert "TPLevel: TP1" in first and "ExitQtyPct: 50.0" in first
        assert "TPLevel: TP2" in second and "ExitQtyPct: 100.0" in second
        assert parser.parse(second).exit_qty_pct == 1.0

    def test_tp2_ignored_when_switch_false(self, monkeypatch):
        self._profile(monkeypatch, multi_tp_enabled=False, tp2_r=2.5)
        self._open("BREAKINGTRADE-TAIL")
        monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": 600.0)
        assert tp_watch.check(datetime(2026, 9, 7, 10, 40)) == 1
        assert tp_watch.check(datetime(2026, 9, 7, 10, 41)) == 0

    def test_tp2_not_used_when_tp1_books_everything(self, monkeypatch):
        self._profile(monkeypatch, tp_levels={"TP1": 1.0}, tp2_r=2.5)
        assert tp_watch._levels_for("BREAKINGTRADE-TAIL") == (("TP1",), (1.0,))

    def test_next_level_respects_a_single_level_ladder(self):
        assert tp_watch._next_level(None, ("TP1",)) == "TP1"
        assert tp_watch._next_level("TP1", ("TP1",)) is None
