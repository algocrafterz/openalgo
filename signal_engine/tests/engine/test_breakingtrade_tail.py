"""BREAKINGTRADE-TAIL: the first B-E TPO tail per stock, entered MIS at market as its TPO closes.

Owner rules (2026-12-29): letters B-E only; first valid tail decides the stock for the day (a
skip consumes it too); multi-letter and two-sided tails are skipped; entry reference is the TPO
close; LONG SL = TPO low, TP1 = entry + (close - low); SHORT mirrors; TP1 exits 100%; late
window 8 minutes after the TPO close; no entry at or after 12:00; price band 250-10000; stop
floor 0.40%; min_rr 0.5 for this strategy only. The strategy needs no Telegram chat id.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

import signal_engine.common.config as _se_config
from signal_engine.intake import ingest_outbox, validator
from signal_engine.engine import strategies
from signal_engine.analysis.breakingtrade import (
    alerts,
    eod_summary,
    store,
    tail_watch,
    tp_watch,
    trigger,
)
from signal_engine.analysis.breakingtrade.api_scan import build_market_profile_frame
from signal_engine.analysis.breakingtrade.extractor import (
    format_tail_tpo,
    parse_tail_letters,
    parse_tail_tpo,
)
from signal_engine.common.config import TelegramChannel, _parse_channel, validate_channels
from signal_engine.common.config import settings as real_settings
from signal_engine.engine.models import Direction, ValidationStatus
from signal_engine.intake.normalizer import normalize
from signal_engine.intake.parser import parse
from signal_engine.tests.conftest import make_signal
from signal_engine.common.timeutils import IST

# The alerts table stamps rows with the wall clock, and the one-decision-per-day check reads
# that date, so the scenario day is today.
DAY = datetime.now(IST).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
TODAY = DAY.strftime("%Y-%m-%d")


def at(hh, mm, ss=0):
    return DAY.replace(hour=hh, minute=mm, second=ss)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_DB_PATH", str(tmp_path / "breakingtrade.db"))

    def _no_telegram(*args, **kwargs):
        raise AssertionError("BREAKINGTRADE-TAIL must never post to Telegram")

    monkeypatch.setattr(alerts, "send", _no_telegram)
    monkeypatch.setattr(alerts, "_current_phase", lambda: "analyze")


def _settings(enabled=True, profiles=None):
    return SimpleNamespace(
        telegram_channels=(
            TelegramChannel(name="intraday-breakingtrade-tail-analyze", id=None, enabled=enabled),
            TelegramChannel(name="intraday-breakingtrade-tail-live", id=None, enabled=False),
            TelegramChannel(name="intraday-breakingtrade-ri-analyze", id=-3, enabled=False),
        ),
        strategy_profiles=profiles
        if profiles is not None
        else {"BREAKINGTRADE-TAIL": dict(real_settings.strategy_profiles["BREAKINGTRADE-TAIL"])},
    )


def _bars(letter, rows):
    """rows: (high, low, close) for the six 5m bars of TPO `letter`, plus one bar after it."""
    start = datetime.combine(DAY.date(), trigger.TPO_WINDOWS[letter][0])
    return pd.DataFrame(
        [
            {"timestamp": pd.Timestamp(start + timedelta(minutes=5 * i)), "open": c,
             "high": h, "low": lo, "close": c, "volume": 1000}
            for i, (h, lo, c) in enumerate(rows)
        ]
    )


# A B period: high 510, low 490, last bar closes 505. The 10:15 bar (7th) must not count.
B_ROWS = [(500, 490, 495), (505, 494, 500), (510, 498, 506), (508, 500, 504),
          (507, 501, 503), (506, 502, 505), (530, 470, 520)]


def _frame(rows):
    """rows: (symbol, price, Tail cell text)."""
    return pd.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "price": [r[1] for r in rows],
            "tail_tpo": [format_tail_tpo(parse_tail_letters(r[2])) for r in rows],
        }
    )


@pytest.fixture
def market(monkeypatch):
    """Tail enabled, bars and quotes served from dicts the test fills in."""
    monkeypatch.setattr(_se_config, "settings", _settings())
    feed = {"bars": {}, "ltp": {}, "bar_calls": []}

    def fetch_bars(symbol, day, exchange="NSE"):
        feed["bar_calls"].append(symbol)
        return feed["bars"].get(symbol, pd.DataFrame())

    monkeypatch.setattr("signal_engine.analysis.breakingtrade.validate.fetch_bars", fetch_bars)
    monkeypatch.setattr(eod_summary, "fetch_ltp", lambda s, exchange="NSE": feed["ltp"].get(s))
    return feed


def _rows():
    with alerts._connect() as conn:
        return conn.execute(
            "SELECT kind, symbol, strategy, direction, scan, message, engine_status, "
            "engine_channel FROM outbox ORDER BY rowid"
        ).fetchall()


def _decisions():
    """_rows() without the 'tail_deferred' notes: a deferral consumes nothing."""
    return [r for r in _rows() if r[0] != alerts.TAIL_DEFERRED_KIND]


# --------------------------------------------------------------------------------------------


class TestParseTailLetters:
    def test_single_tail_from_the_api_cell(self):
        assert parse_tail_letters("Buy Tail [B]  buyingTail {B}") == [("buy", ("B",))]

    def test_a_and_d_are_both_listed(self):
        cell = "Buy Tail [A]  buyingTail {A}  Sell Tail [D]  sellingTail {D}"
        assert parse_tail_letters(cell) == [("buy", ("A",)), ("sell", ("D",))]

    def test_early_tails_are_ignored(self):
        cell = "Early Buy \u25cf\u25cf\u25cf 09:15  devBuyingTail_Strong"
        assert parse_tail_letters(cell) == []
        assert parse_tail_letters("Sell Tail [C]  sellingTail {C}  " + cell) == [("sell", ("C",))]

    @pytest.mark.parametrize("cell", ["\u2014", "-", "", None, float("nan")])
    def test_empty_cell_gives_nothing(self, cell):
        assert parse_tail_letters(cell) == []

    def test_multi_letter_marker(self):
        assert parse_tail_letters('Buy Tail [B,C]  buyingTail {["B","C"]}') == [
            ("buy", ("B", "C"))
        ]

    def test_label_only_fallback(self):
        assert parse_tail_letters("Sell Tail [E]") == [("sell", ("E",))]

    def test_browser_run_together_text(self):
        assert parse_tail_letters("Buy Tail [B]buyingTail {B}") == [("buy", ("B",))]

    def test_api_frame_round_trip(self):
        rows = [{"stockName": "TCS", "tails": ['buyingTail {["B","C"]}', "sellingTail {D}"]}]
        frame = build_market_profile_frame(rows)
        tails = parse_tail_letters(frame["Tail"].iloc[0])
        assert tails == [("buy", ("B", "C")), ("sell", ("D",))]
        assert parse_tail_tpo(format_tail_tpo(tails)) == tails

    def test_tail_tpo_lands_in_the_stored_payload(self):
        from signal_engine.analysis.breakingtrade.extractor import (
            Snapshot,
            _normalize_market_profile,
        )

        raw = pd.DataFrame(
            {
                "Name": ["TCS"], "Sector": ["IT"], "Price": [500.0], "Change%": [1.0],
                "IB %": ["1.2"], "Opening": ["In Value"], "OpenDrive": ["\u2014"],
                "Tail": ["Sell Tail [D]  sellingTail {D}"], "SinglePrint": ["\u2014"],
                "Poor H/L": ["\u2014"], "Day Type": ["Normal"], "TPO Pos": ["In VA"],
                "TPO Pos (Prev)": ["In PDR"],
            }
        )
        frame = _normalize_market_profile(raw)
        assert frame["tail_tpo"].iloc[0] == "sell:D"
        store.save_snapshot(Snapshot(kind="market_profile", captured_at=at(11, 16), frame=frame))
        import json
        import sqlite3

        with sqlite3.connect(store._DB_PATH) as conn:
            payload = json.loads(conn.execute("SELECT payload FROM poll_data").fetchone()[0])
        assert payload["tail_tpo"] == "sell:D"


class TestEligibility:
    def test_a_and_f_to_l_are_ignored(self):
        assert tail_watch.first_tail([("buy", ("A",)), ("sell", ("F",))]) is None

    def test_a_plus_d_trades_only_d(self):
        pick = tail_watch.first_tail([("buy", ("A",)), ("sell", ("D",))])
        assert (pick.side, pick.letter, pick.skip_reason) == ("sell", "D", None)

    def test_earliest_b_to_e_wins(self):
        pick = tail_watch.first_tail([("sell", ("D",)), ("buy", ("C",))])
        assert (pick.side, pick.letter) == ("buy", "C")

    def test_same_letter_on_both_sides_is_skipped(self):
        pick = tail_watch.first_tail([("buy", ("B",)), ("sell", ("B",))])
        assert "both" in pick.skip_reason

    def test_multi_letter_is_skipped(self):
        pick = tail_watch.first_tail([("buy", ("B", "C"))])
        assert pick.letter == "B" and "multi-letter" in pick.skip_reason

    def test_a_containing_multi_letter_is_skipped(self):
        pick = tail_watch.first_tail([("buy", ("A", "B"))])
        assert pick.letter == "B" and "multi-letter" in pick.skip_reason

    def test_tail_seen_during_its_own_tpo_is_not_consumed(self, market):
        market["bars"]["TCS"] = _bars("C", B_ROWS)
        frame = _frame([("TCS", 500.0, "Buy Tail [C]  buyingTail {C}")])
        assert tail_watch.emit(frame, at(10, 31), at(10, 31)) == 0
        assert _rows() == [] and market["bar_calls"] == []

    def test_vendor_stamp_before_close_defers(self, market):
        market["bars"]["TCS"] = _bars("B", B_ROWS)
        frame = _frame([("TCS", 500.0, "Buy Tail [B]  buyingTail {B}")])
        assert tail_watch.emit(frame, at(10, 14), at(10, 15, 30)) == 0
        assert _decisions() == []
        assert [r[0] for r in _rows()] == ["tail_deferred"]


class TestTpoOhlc:
    def test_b_high_low_close(self):
        ohlc = trigger.tpo_ohlc(_bars("B", B_ROWS), "B")
        assert (ohlc.high, ohlc.low, ohlc.close) == (510.0, 490.0, 505.0)
        assert ohlc.last_bar_at.time().strftime("%H:%M") == "10:10"

    def test_missing_bar_gives_none(self):
        assert trigger.tpo_ohlc(_bars("B", B_ROWS[:5]), "B") is None

    def test_the_bar_at_the_tpo_end_is_excluded(self):
        ohlc = trigger.tpo_ohlc(_bars("B", B_ROWS), "B")
        assert ohlc.high != 530.0 and ohlc.low != 470.0

    def test_unknown_letter_gives_none(self):
        assert trigger.tpo_ohlc(_bars("B", B_ROWS), "A") is None

    def test_windows(self):
        assert {k: (v[0].strftime("%H:%M"), v[1].strftime("%H:%M"))
                for k, v in trigger.TPO_WINDOWS.items()} == {
            "B": ("09:45", "10:15"), "C": ("10:15", "10:45"),
            "D": ("10:45", "11:15"), "E": ("11:15", "11:45"),
        }


OHLC = trigger.TpoOhlc(high=510.0, low=490.0, close=505.0, last_bar_at=at(10, 10))


class TestPlanTail:
    def test_long_levels(self):
        plan, why = trigger.plan_trade_tail("TCS", "buy", "B", OHLC, 506.0, at(10, 16))
        assert why is None
        assert (plan.direction, plan.entry, plan.stop, plan.targets) == ("up", 505.0, 490.0, [520.0])
        assert plan.reward_risk == 1.0 and plan.risk_per_share == 15.0

    def test_short_levels(self):
        plan, why = trigger.plan_trade_tail("TCS", "sell", "B", OHLC, 504.0, at(10, 16))
        assert why is None
        assert (plan.direction, plan.entry, plan.stop, plan.targets) == ("down", 505.0, 510.0, [500.0])

    def test_long_already_past_sl(self):
        plan, why = trigger.plan_trade_tail("TCS", "buy", "B", OHLC, 489.0, at(10, 16))
        assert plan is None and "past SL" in why

    def test_long_already_past_tp(self):
        plan, why = trigger.plan_trade_tail("TCS", "buy", "B", OHLC, 520.0, at(10, 16))
        assert plan is None and "past TP1" in why

    def test_short_already_past_tp_and_sl(self):
        assert "past TP1" in trigger.plan_trade_tail("T", "sell", "B", OHLC, 500.0)[1]
        assert "past SL" in trigger.plan_trade_tail("T", "sell", "B", OHLC, 510.0)[1]

    def test_zero_risk_gives_none(self):
        flat = trigger.TpoOhlc(high=510.0, low=505.0, close=505.0, last_bar_at=at(10, 10))
        plan, why = trigger.plan_trade_tail("TCS", "buy", "B", flat, 506.0)
        assert plan is None and "zero risk" in why

    def test_no_quote_is_a_skip(self):
        assert trigger.plan_trade_tail("TCS", "buy", "B", OHLC, None)[1] == "no live quote"


class TestMinStop:
    def test_stop_under_the_floor_is_skipped(self):
        tight = trigger.TpoOhlc(high=1001.0, low=998.0, close=1000.0, last_bar_at=at(10, 10))
        plan, why = trigger.plan_trade_tail("X", "buy", "B", tight, 1000.5, min_sl_pct=0.0025)
        assert plan is None and "below minimum" in why

    def test_stop_at_the_floor_is_kept(self):
        ok = trigger.TpoOhlc(high=1001.0, low=997.5, close=1000.0, last_bar_at=at(10, 10))
        plan, _ = trigger.plan_trade_tail("X", "buy", "B", ok, 1000.5, min_sl_pct=0.0025)
        assert plan is not None

    def test_profile_floor_040_skips_030_and_passes_045(self):
        floor = real_settings.strategy_profiles["BREAKINGTRADE-TAIL"]["min_sl_pct"]
        assert floor == 0.004
        lo30 = trigger.TpoOhlc(high=1001.0, low=997.0, close=1000.0, last_bar_at=at(10, 10))
        plan, why = trigger.plan_trade_tail("X", "buy", "B", lo30, 1000.0, min_sl_pct=floor)
        assert plan is None and "below minimum" in why and "0.4000%" in why
        lo45 = trigger.TpoOhlc(high=1001.0, low=995.5, close=1000.0, last_bar_at=at(10, 10))
        plan, _ = trigger.plan_trade_tail("X", "buy", "B", lo45, 1000.0, min_sl_pct=floor)
        assert plan is not None

    def test_validator_floor_is_the_profile_value(self):
        tag = strategies.BREAKINGTRADE_TAIL
        bad = make_signal(strategy=tag, entry=1000.0, sl=997.0, tp=1003.0)
        good = make_signal(strategy=tag, entry=1000.0, sl=995.5, tp=1004.5, symbol="INFY")
        assert validator._check_sl_distance(bad).status == ValidationStatus.IGNORED
        assert validator._check_sl_distance(good) is None


class TestLateWindow:
    def _emit(self, market, letter, now, cell=None, captured=None):
        market["bars"]["TCS"] = _bars(letter, B_ROWS)
        market["ltp"]["TCS"] = 506.0
        frame = _frame([("TCS", 505.0, cell or f"Buy Tail [{letter}]  buyingTail {{{letter}}}")])
        return tail_watch.emit(frame, captured or now, now)

    def test_b_seen_at_1020_is_accepted(self, market):
        assert self._emit(market, "B", at(10, 20)) == 1
        assert _rows()[0][0] == "trade_signal_tail"

    def test_b_seen_at_1025_is_late(self, market):
        assert self._emit(market, "B", at(10, 25)) == 0
        ((kind, *_rest, message, _s, _c),) = _rows()
        assert kind == "tail_skip" and "late" in message

    def test_c_at_1046_accepted_and_1101_late(self, market):
        assert self._emit(market, "C", at(10, 46)) == 1
        market["bars"]["INFY"] = _bars("C", B_ROWS)
        market["ltp"]["INFY"] = 506.0
        frame = _frame([("INFY", 505.0, "Sell Tail [C]  sellingTail {C}")])
        assert tail_watch.emit(frame, at(11, 1), at(11, 1)) == 0
        assert _rows()[-1][0] == "tail_skip" and "late" in _rows()[-1][5]

    @pytest.mark.parametrize(
        "letter,close,first_poll,retry_poll",
        [("C", (10, 45), (10, 46), (10, 50)), ("D", (11, 15), (11, 16), (11, 20)),
         ("E", (11, 45), (11, 46), (11, 50))],
    )
    def test_tail_deferred_at_the_regular_poll_is_taken_at_the_retry_mark(
        self, market, letter, close, first_poll, retry_poll
    ):
        market["bars"]["TCS"] = _bars(letter, B_ROWS)
        market["ltp"]["TCS"] = 506.0
        frame = _frame([("TCS", 505.0, f"Buy Tail [{letter}]  buyingTail {{{letter}}}")])
        # Regular poll: vendor stamp still 3 min before the TPO close -> deferred, not consumed.
        stale = at(*close) - timedelta(minutes=3)
        assert tail_watch.emit(frame, stale, at(*first_poll)) == 0
        assert _decisions() == []
        # Retry mark (+5 min): vendor stamp now past the close, still inside TAIL_MAX_DELAY_MIN.
        fresh = at(*close) + timedelta(minutes=1)
        assert tail_watch.emit(frame, fresh, at(*retry_poll)) == 1
        assert _decisions()[0][0] == "trade_signal_tail" and _decisions()[0][4] == "TPO Tail"

    def test_a_tail_first_visible_at_the_retry_mark_is_accepted(self, market):
        assert self._emit(market, "C", at(10, 50), captured=at(10, 46)) == 1
        assert self._emit(market, "D", at(11, 20), captured=at(11, 16)) == 0  # TCS already decided
        assert [r[0] for r in _rows()] == ["trade_signal_tail"]

    def test_the_retry_marks_stay_inside_the_late_window(self):
        for letter, retry in (("C", (10, 50)), ("D", (11, 20)), ("E", (11, 50))):
            end = tail_watch.tpo_end(letter, at(0, 0))
            assert at(*retry) - end <= timedelta(minutes=tail_watch.TAIL_MAX_DELAY_MIN)

    def test_nothing_at_or_after_1200(self, market):
        assert self._emit(market, "E", at(12, 0)) == 0
        assert _rows() == []

    def test_nothing_before_1015(self, market):
        assert self._emit(market, "B", at(10, 14, 59)) == 0
        assert _rows() == []

    def test_missing_bars_defer_without_consuming(self, market):
        market["ltp"]["TCS"] = 506.0
        market["bars"]["TCS"] = _bars("B", B_ROWS[:5])
        frame = _frame([("TCS", 505.0, "Buy Tail [B]  buyingTail {B}")])
        assert tail_watch.emit(frame, at(10, 16), at(10, 16)) == 0
        assert _decisions() == []
        market["bars"]["TCS"] = _bars("B", B_ROWS)
        assert tail_watch.emit(frame, at(10, 20), at(10, 20)) == 1


class TestPriceBand:
    def test_snapshot_price_outside_the_band_is_skipped_without_fetching(self, market):
        frame = _frame([("PENNY", 120.0, "Buy Tail [B]  buyingTail {B}"),
                        ("MRF", 12000.0, "Sell Tail [B]  sellingTail {B}")])
        assert tail_watch.emit(frame, at(10, 16), at(10, 16)) == 0
        assert [r[0] for r in _rows()] == ["tail_skip", "tail_skip"]
        assert market["bar_calls"] == []

    def test_band_comes_from_the_profile_and_both_engines_apply_it(self):
        from signal_engine.engine.risk_store import RiskStore
        from signal_engine.engine.runtime import apply_trade_mode, build_risk_engine

        profile = real_settings.strategy_profiles["BREAKINGTRADE-TAIL"]
        assert (profile["min_entry_price"], profile["max_entry_price"]) == (250.0, 10000.0)
        assert profile["min_sl_pct"] == 0.004 and profile["product"] == "MIS"
        assert profile["tp_levels"] == {"TP1": 0.5}  # 50% at TP1, runner to the time exit
        import tempfile

        for mode in ("analyze", "live"):
            with tempfile.TemporaryDirectory() as tmp:
                engine = build_risk_engine(RiskStore(db_path=f"{tmp}/risk.db"), trade_mode=mode)
                apply_trade_mode(engine, mode)
                assert engine._price_band_for("BREAKINGTRADE-TAIL") == (250.0, 10000.0)


class TestDedupe:
    def _go(self, market, now, cell="Buy Tail [B]  buyingTail {B}", symbol="TCS", letter="B"):
        market["bars"][symbol] = _bars(letter, B_ROWS)
        market["ltp"][symbol] = 506.0
        return tail_watch.emit(_frame([(symbol, 505.0, cell)]), now, now)

    def test_a_second_poll_emits_nothing(self, market):
        assert self._go(market, at(10, 16)) == 1
        assert self._go(market, at(10, 20)) == 0
        assert len(_rows()) == 1

    def test_a_skip_blocks_a_later_d_tail(self, market):
        assert self._go(market, at(10, 16), cell='Buy Tail [B,C]  buyingTail {["B","C"]}') == 0
        assert _rows()[0][0] == "tail_skip"
        later = "Buy Tail [B,C]  buyingTail {[\"B\",\"C\"]}  Sell Tail [D]  sellingTail {D}"
        assert self._go(market, at(11, 16), cell=later, letter="D") == 0
        assert len(_rows()) == 1

    def test_fresh_process_is_still_deduped(self, market):
        assert self._go(market, at(10, 16)) == 1
        assert alerts.tail_decided_today("TCS", TODAY) is True
        assert self._go(market, at(10, 20)) == 0

    def test_next_day_is_allowed(self, market):
        assert self._go(market, at(10, 16)) == 1
        assert alerts.tail_decided_today("TCS", (DAY + timedelta(days=1)).strftime("%Y-%m-%d")) is False

    def test_disabled_channel_writes_nothing(self, market, monkeypatch):
        monkeypatch.setattr(_se_config, "settings", _settings(enabled=False))
        assert self._go(market, at(10, 16)) == 0
        assert _rows() == []


class TestRouting:
    def test_channel_name_is_the_tail_analyze_entry(self):
        assert alerts.channel_name_for("trade_signal_tail") == "intraday-breakingtrade-tail-analyze"

    def test_tail_enabled_follows_the_flag(self, monkeypatch):
        monkeypatch.setattr(_se_config, "settings", _settings(True))
        assert alerts.tail_enabled() is True
        monkeypatch.setattr(_se_config, "settings", _settings(False))
        assert alerts.tail_enabled() is False

    def test_outbox_only_channel_has_no_chat_id(self, monkeypatch):
        monkeypatch.setattr(_se_config, "settings", _settings(True))
        assert alerts.chat_id_for("trade_signal_tail") is None

    def test_queued_row_is_pending_on_the_tail_channel(self, market):
        assert TestDedupe()._go(market, at(10, 16)) == 1
        ((kind, symbol, strategy, direction, scan, _m, status, channel),) = _rows()
        assert (kind, symbol, strategy, direction, scan, status, channel) == (
            "trade_signal_tail", "TCS", "BREAKINGTRADE-TAIL", "up", "TPO Tail", "pending",
            "intraday-breakingtrade-tail-analyze",
        )

    def test_tp_hit_routes_to_the_tail_kind(self):
        assert ingest_outbox._route_kind("tp_hit", "BREAKINGTRADE-TAIL") == "trade_signal_tail"
        assert ingest_outbox._route_kind("tp_hit", "BREAKINGTRADE-RI") == "trade_signal_ri"
        assert ingest_outbox._route_kind("tp_hit", "BREAKINGTRADE") == "trade_signal"

    def test_signal_kinds_agree(self):
        assert "trade_signal_tail" in alerts._SIGNAL_KINDS
        assert ingest_outbox.SIGNAL_KINDS == alerts._SIGNAL_KINDS

    @pytest.mark.asyncio
    async def test_drain_gates_pass_without_a_chat_id(self, monkeypatch):
        """Gate 1 (name + enabled) and gate 2 (phase) both pass for the id-less entry."""
        from signal_engine.engine import mode_guard

        monkeypatch.setattr(ingest_outbox, "settings", _settings(True))

        async def analyze():
            return "analyze"

        monkeypatch.setattr(mode_guard, "current_phase", analyze)
        drain = ingest_outbox.OutboxDrain.__new__(ingest_outbox.OutboxDrain)
        assert drain._channel_refusal("intraday-breakingtrade-tail-analyze") is None
        assert await drain._phase_refusal("intraday-breakingtrade-tail-analyze") is None
        assert "disabled" in drain._channel_refusal("intraday-breakingtrade-tail-live")


class TestOutboxOnlyChannel:
    def test_missing_id_parses_to_none(self):
        ch = _parse_channel({"name": "intraday-breakingtrade-tail-analyze", "enabled": True})
        assert ch.id is None and ch.outbox_only and ch.enabled

    def test_numeric_id_still_parses(self):
        assert _parse_channel({"name": "x", "id": "-100"}).id == -100

    def test_two_id_less_entries_are_not_duplicate_ids(self):
        tail = [c for c in _settings().telegram_channels if "-tail-" in c.name]
        assert validate_channels(tuple(tail)) == []

    def test_shipped_config_has_an_id_less_tail_pair(self):
        chans = {c.name: c for c in real_settings.telegram_channels}
        a = chans["intraday-breakingtrade-tail-analyze"]
        live = chans["intraday-breakingtrade-tail-live"]
        assert a.enabled and a.id is None and not live.enabled and live.id is None

    @pytest.mark.asyncio
    async def test_listener_subscribes_to_nothing_but_keeps_running(self, monkeypatch):
        from unittest.mock import AsyncMock

        from telethon import events

        from signal_engine.intake import listener

        seen = {"builders": 0}

        class FakeClient:
            def on(self, builder):
                seen["builders"] += 1
                return lambda handler: handler

            async def disconnect(self):
                seen["disconnected"] = True

        monkeypatch.setattr(events, "NewMessage", lambda **kw: object())
        monkeypatch.setattr(listener, "settings", _settings(True))
        monkeypatch.setattr(listener, "_build_client", lambda: FakeClient())
        retry = AsyncMock(return_value=(0, 0))
        monkeypatch.setattr(listener, "_retry_until_exhausted", retry)
        monkeypatch.setattr(listener.ingest, "register", lambda client: None)
        monkeypatch.setattr(listener.ingest, "close", lambda: None)
        await listener.start_listener(AsyncMock())
        assert seen["builders"] == 0  # no trading subscription
        retry.assert_awaited_once()  # but the client is still served (no early return)


class TestMessage:
    def test_round_trip_through_normalize_and_parse(self):
        plan, _ = trigger.plan_trade_tail("TCS", "sell", "D", OHLC, 504.0, at(11, 16))
        text = alerts.build_trade_signal_message(plan, "BREAKINGTRADE-TAIL", "TPO Tail")
        assert text.splitlines()[0] == "BREAKINGTRADE-TAIL SHORT"
        assert "Runner target" not in text and "R:R: 1:1.0" in text
        signal = parse(normalize(f"[PAPER] {text}"))
        assert signal.strategy == "BREAKINGTRADE-TAIL"
        assert signal.direction == Direction.SHORT
        assert (signal.symbol, signal.entry, signal.sl, signal.tp) == ("TCS", 505.0, 510.0, 500.0)
        assert text.isascii()


class TestWiring:
    def test_registry(self):
        assert strategies.BREAKINGTRADE_TAIL == "BREAKINGTRADE-TAIL"
        assert strategies.channel_base("BREAKINGTRADE-TAIL") == "intraday-breakingtrade-tail"
        assert strategies.REGISTRY["BREAKINGTRADE-TAIL"].tradeable is True

    def test_tp_watch_manages_tail_with_a_half_exit_at_tp1(self):
        assert ("BREAKINGTRADE-TAIL", "trade_signal_tail") in tp_watch._WATCHED_STRATEGIES
        assert tp_watch._levels_for("BREAKINGTRADE-TAIL") == (("TP1",), (0.5, 0.5))
        assert tp_watch._levels_for("BREAKINGTRADE-RI") == (("TP1", "TP1.5", "TP2"),
                                                             (0.5, 0.3, 0.2))

    def test_blacklist_entry_exists(self):
        assert "BREAKINGTRADE-TAIL" in real_settings.blacklist

    def test_sandbox_capital(self):
        assert real_settings.sandbox_capital == 25000

    def test_ri_live_is_off(self):
        chans = {c.name: c for c in real_settings.telegram_channels}
        assert chans["intraday-breakingtrade-ri-live"].enabled is False


class TestMinRrOverride:
    def test_tail_uses_its_own_floor(self):
        assert validator._min_rr_for("BREAKINGTRADE-TAIL") == 0.5
        sig = make_signal(strategy="BREAKINGTRADE-TAIL", entry=1000.0, sl=990.0, tp=1006.0)
        assert validator._check_reward_risk(sig) is None  # R:R 0.6 passes 0.5

    def test_tail_below_its_floor_is_ignored(self):
        sig = make_signal(strategy="BREAKINGTRADE-TAIL", entry=1000.0, sl=990.0, tp=1004.0)
        result = validator._check_reward_risk(sig)
        assert result.status == ValidationStatus.IGNORED and "minimum 0.5" in result.reason

    @pytest.mark.parametrize("tag", ["BREAKINGTRADE-RI", "BREAKINGTRADE", "ORB"])
    def test_other_strategies_keep_the_global_floor(self, tag):
        assert validator._min_rr_for(tag) == real_settings.min_rr == 0.75
        sig = make_signal(strategy=tag, entry=1000.0, sl=990.0, tp=1006.0)
        assert validator._check_reward_risk(sig).status == ValidationStatus.IGNORED

    def test_missing_key_falls_back(self, monkeypatch):
        fake = SimpleNamespace(min_rr=0.75, strategy_profiles={"BREAKINGTRADE-TAIL": {}})
        monkeypatch.setattr(validator, "settings", fake)
        assert validator._min_rr_for("BREAKINGTRADE-TAIL") == 0.75

    def test_parsed_from_yaml(self):
        from signal_engine.common.config import _parse_strategy_profiles

        parsed = _parse_strategy_profiles(
            {"strategy_profiles": {"A": {"min_rr": 0.4}, "B": {"product": "MIS"}}}
        )
        assert parsed["A"]["min_rr"] == 0.4 and "min_rr" not in parsed["B"]

    def test_effective_limits_line_shows_it(self, tmp_path):
        from signal_engine.engine.risk_store import RiskStore
        from signal_engine.engine.runtime import apply_trade_mode, build_risk_engine, log_effective_limits

        engine = build_risk_engine(RiskStore(db_path=str(tmp_path / "r.db")), trade_mode="analyze")
        apply_trade_mode(engine, "analyze")
        text = "\n".join(log_effective_limits(engine, "analyze", 25_000))
        assert "enabled channels=intraday-breakingtrade-tail-analyze" in text
        assert (
            "strategy BREAKINGTRADE-TAIL price band=250-10000 min_sl_pct=0.40% (0 = no filter) "
            "min_rr=0.5" in text
        )
        assert text.isascii()
