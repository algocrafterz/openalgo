"""BreakingTrade database outbox: signals reach the engine without Telegram.

The poller writes a trade signal or a TP exit as a pending row in breakingtrade.db; the engine's
drain (signal_engine/intake/ingest_outbox.py) claims it atomically, applies the two Telegram-path gates
(channel enabled, analyze/live phase), and hands it to main.handle_message inside the row's
freshness scope. These tests pin that contract, the crash windows and the migration.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import sqlite3
import threading
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from signal_engine.engine import db
from signal_engine.intake import freshness, ingest_outbox, listener
from signal_engine.analysis.breakingtrade import alerts, store, tp_watch
from signal_engine.common.config import TelegramChannel
from signal_engine.common.config import settings as real_settings
from signal_engine.intake.ingest_outbox import OutboxDrain
from signal_engine.engine.models import (
    Direction,
    OrderStatus,
    TradeResult,
    ValidationResult,
    ValidationStatus,
)
from signal_engine.intake.normalizer import normalize
from signal_engine.intake.parser import parse
from signal_engine.tests.instant_backoff import instant_backoff  # noqa: F401
from signal_engine.tests.pipeline_fixtures import tracker_mock
from signal_engine.common.timeutils import IST

REPO = Path(__file__).resolve().parents[3]
LIMIT = real_settings.stale_signal_seconds

CHANNELS = (
    TelegramChannel(name="intraday-breakingtrade-analyze", id=-1, enabled=True),
    TelegramChannel(name="intraday-breakingtrade-live", id=-2, enabled=False),
    TelegramChannel(name="intraday-breakingtrade-ri-analyze", id=-3, enabled=True),
    TelegramChannel(name="intraday-breakingtrade-ri-live", id=-4, enabled=False),
    TelegramChannel(name="intraday-breakingtrade-watchlist-analyze", id=-5, enabled=False),
    # BREAKINGTRADE-TAIL: outbox-only, no Telegram id.
    TelegramChannel(name="intraday-breakingtrade-tail-analyze", id=None, enabled=True),
    TelegramChannel(name="intraday-breakingtrade-tail-live", id=None, enabled=False),
)


def _now() -> datetime:
    return datetime.now(IST).replace(tzinfo=None, microsecond=0)


def _plan(symbol="TCS", direction="up"):
    return SimpleNamespace(
        symbol=symbol,
        direction=direction,
        entry=2283.1,
        stop=2270.0,
        targets=[2310.0, 2325.0, 2340.0],
        triggered_at=None,
    )


def _unwrap(fn):
    while getattr(fn, "_outbox_probe", None) is True:
        fn = fn._outbox_original
    return fn


@pytest.fixture(autouse=True)
def _restore_send_order():
    """The drain wraps main.send_order and executor.send_order once per process. Put the real
    functions back after every test so no wrapper outlives the test that installed it."""
    from signal_engine.engine import executor, main

    before = {m: _unwrap(m.send_order) for m in (main, executor)}
    yield
    for module, original in before.items():
        module.send_order = original


@pytest.fixture
def env(tmp_path, monkeypatch):
    """One throwaway breakingtrade.db for the poller side and the drain side, no Telegram."""
    path = str(tmp_path / "breakingtrade.db")
    monkeypatch.setattr(store, "_DB_PATH", path)
    monkeypatch.setattr(ingest_outbox, "DB_PATH", path)
    state = SimpleNamespace(phase="analyze", path=path, sent=[])

    def _no_telegram(*args, **kwargs):
        state.sent.append(args)
        raise AssertionError("a trade signal must never reach Telegram")

    monkeypatch.setattr(alerts, "_current_phase", lambda: state.phase)
    monkeypatch.setattr(alerts, "send", _no_telegram)
    monkeypatch.setattr(alerts.httpx, "post", _no_telegram)
    monkeypatch.setattr(
        ingest_outbox,
        "settings",
        SimpleNamespace(telegram_channels=CHANNELS, stale_signal_seconds=LIMIT),
    )
    monkeypatch.setattr(listener.mode_guard, "current_phase", AsyncMock(return_value="analyze"))
    conn = sqlite3.connect(path)
    conn.executescript(alerts._SCHEMA)
    alerts._add_missing_columns(conn)
    ingest_outbox.ensure_schema(conn, now=datetime.now(UTC) - timedelta(days=2))
    conn.close()
    return state


def _queue_entry(
    strategy="BREAKINGTRADE", kind="trade_signal", symbol="TCS", age=0, direction="up"
):
    plan = _plan(symbol, direction)
    alerts.record(
        kind,
        alerts.build_trade_signal_message(plan, strategy, "Runaway"),
        symbol=symbol,
        direction=direction,
        scan="Runaway",
        strategy=strategy,
        when=_now() - timedelta(seconds=age),
    )
    return _last_id()


def _queue_exit(
    level="TP1", pct=50.0, strategy="BREAKINGTRADE", kind="trade_signal", symbol="TCS", age=0
):
    tp_watch._send_tp_hit(symbol, "LONG", 2296.1, level, pct, strategy, kind)
    rid = _last_id()
    if age:
        _set(rid, created_at=(_now() - timedelta(seconds=age)).isoformat(sep=" "))
    return rid


def _last_id() -> int:
    with sqlite3.connect(ingest_outbox.DB_PATH) as conn:
        return conn.execute("SELECT MAX(rowid) FROM outbox").fetchone()[0]


def _set(rid: int, **cols) -> None:
    sets = ", ".join(f"{k} = ?" for k in cols)
    with sqlite3.connect(ingest_outbox.DB_PATH) as conn:
        conn.execute(f"UPDATE outbox SET {sets} WHERE rowid = ?", (*cols.values(), rid))


def _row(rid: int) -> dict:
    with sqlite3.connect(ingest_outbox.DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        return dict(
            conn.execute("SELECT rowid AS id, * FROM outbox WHERE rowid = ?", (rid,)).fetchone()
        )


def _status(rid: int) -> str:
    return _row(rid)["engine_status"]


class Recorder:
    """A stand-in for handle_message that records what the drain handed it."""

    def __init__(self, fail_times=0, write_ledger=False):
        self.calls: list[tuple[str, datetime | None]] = []
        self.fail_times = fail_times
        self.write_ledger = write_ledger

    async def __call__(self, text):
        self.calls.append((text, freshness.current_origin()))
        if len(self.calls) <= self.fail_times:
            raise RuntimeError("broker unreachable")
        if self.write_ledger:
            signal = parse(normalize(text))
            if signal.direction == Direction.EXIT:
                db.save_tracker_exit(
                    strategy=signal.strategy,
                    symbol=signal.symbol,
                    entry=0,
                    sl=0,
                    tp=0,
                    quantity=10,
                    exit_price=1.0,
                    pnl=0.0,
                    exit_types=["TP1"],
                )
            else:
                db.save_declined(signal, stage="test", reason="recorded for the sig_id lookup")


# ---------------------------------------------------------------------------------------------
# delivery, strategy mapping, no Telegram
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_both_profiles_are_delivered_to_the_engine_with_their_own_strategy(env):
    a = _queue_entry("BREAKINGTRADE", "trade_signal", symbol="TCS")
    b = _queue_entry("BREAKINGTRADE-RI", "trade_signal_ri", symbol="INFY")
    handle = Recorder()
    assert await OutboxDrain(handle).drain_once() == 2
    parsed = {parse(normalize(t)).symbol: parse(normalize(t)) for t, _ in handle.calls}
    assert parsed["TCS"].strategy == "BREAKINGTRADE"
    assert parsed["INFY"].strategy == "BREAKINGTRADE-RI"
    assert {_status(a), _status(b)} == {"consumed"}
    assert _row(a)["delivered"] == 1 and _row(b)["delivered"] == 1
    # the engine's idempotency key: deterministic, distinct per signal, carried as SigID
    assert parsed["TCS"].sig_id == _row(a)["engine_sig_id"]
    assert parsed["INFY"].sig_id == _row(b)["engine_sig_id"]
    assert parsed["TCS"].sig_id != parsed["INFY"].sig_id
    assert env.sent == []


@pytest.mark.asyncio
async def test_a_tail_entry_and_its_tp_exit_reach_the_engine_with_no_chat_id(env):
    """BREAKINGTRADE-TAIL's channel entries have no Telegram id: the drain's gates (name,
    enabled, phase) still pass, and the entry and its 100% TP1 exit are both handed over."""
    a = _queue_entry("BREAKINGTRADE-TAIL", "trade_signal_tail", symbol="SBIN")
    b = _queue_exit("TP1", 100.0, strategy="BREAKINGTRADE-TAIL", kind="trade_signal_tail",
                    symbol="SBIN")
    assert _row(a)["engine_channel"] == "intraday-breakingtrade-tail-analyze"
    assert _row(b)["engine_channel"] == "intraday-breakingtrade-tail-analyze"
    handle = Recorder()
    assert await OutboxDrain(handle).drain_once() == 2
    parsed = [parse(normalize(t)) for t, _ in handle.calls]
    assert [p.strategy for p in parsed] == ["BREAKINGTRADE-TAIL", "BREAKINGTRADE-TAIL"]
    assert {_status(a), _status(b)} == {"consumed"}
    assert env.sent == []


@pytest.mark.asyncio
async def test_a_tail_entry_in_live_phase_is_refused_by_the_disabled_live_entry(env):
    env.phase = "live"
    a = _queue_entry("BREAKINGTRADE-TAIL", "trade_signal_tail", symbol="SBIN")
    handle = Recorder()
    await OutboxDrain(handle).drain_once()
    assert handle.calls == [] and _status(a) == "declined"


def test_each_message_maps_to_its_own_strategy_profile():
    """BREAKINGTRADE and BREAKINGTRADE-RI each resolve to their own strategy_profiles entry."""
    from signal_engine.engine import strategies

    for strategy in ("BREAKINGTRADE", "BREAKINGTRADE-RI", "BREAKINGTRADE-TAIL"):
        text = alerts.build_trade_signal_message(_plan(), strategy, "Runaway")
        signal = parse(normalize(f"[PAPER] {text}"))
        assert signal.strategy == strategy
        assert signal.strategy in real_settings.strategy_profiles
    assert strategies.BREAKINGTRADE == "BREAKINGTRADE"
    assert strategies.BREAKINGTRADE_RI == "BREAKINGTRADE-RI"
    assert strategies.BREAKINGTRADE_TAIL == "BREAKINGTRADE-TAIL"
    assert (
        real_settings.strategy_profiles["BREAKINGTRADE"]
        is not real_settings.strategy_profiles["BREAKINGTRADE-RI"]
    )
    assert (
        real_settings.strategy_profiles["BREAKINGTRADE-TAIL"]
        is not real_settings.strategy_profiles["BREAKINGTRADE-RI"]
    )


@pytest.mark.asyncio
async def test_no_telegram_or_network_call_is_made_for_any_signal_kind(env, monkeypatch):
    calls = []

    def boom(name):
        def _f(*a, **k):
            calls.append(name)
            raise AssertionError(f"outbound call: {name}")

        return _f

    for fn in ("get", "post", "put", "request"):
        monkeypatch.setattr(httpx, fn, boom(f"httpx.{fn}"))
    monkeypatch.setattr(httpx.Client, "send", boom("httpx.Client.send"))
    for strategy, kind in (
        ("BREAKINGTRADE", "trade_signal"),
        ("BREAKINGTRADE-WATCHLIST", "trade_signal_watchlist"),
        ("BREAKINGTRADE-RI", "trade_signal_ri"),
        ("BREAKINGTRADE-TAIL", "trade_signal_tail"),
    ):
        _queue_entry(strategy, kind, symbol="TCS")
        tp_watch._send_tp_hit("TCS", "LONG", 2296.1, "TP1", 50.0, strategy, kind)
    handle = Recorder()
    await OutboxDrain(handle).drain_once()
    assert calls == [] and env.sent == []


def test_record_with_deliver_true_still_never_calls_send_for_a_signal_kind(env):
    assert alerts.record("trade_signal", "msg", symbol="X", strategy="S", deliver=True) is True
    assert env.sent == []


def test_outbox_kinds_match_the_poller_signal_kinds():
    assert ingest_outbox.SIGNAL_KINDS == alerts._SIGNAL_KINDS


# ---------------------------------------------------------------------------------------------
# entry freshness, exit exemption, position safety (the real pipeline)
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_stale_entry_is_refused_by_the_engine_and_recorded_expired(env):
    from signal_engine.engine import main

    rid = _queue_entry(age=LIMIT + 120)
    with (
        patch.object(main, "_decline", AsyncMock()) as decline,
        patch.object(main, "_handle_entry", AsyncMock()) as entry,
        patch.object(main, "validate") as validate,
    ):
        await OutboxDrain(main.handle_message).drain_once()
    entry.assert_not_awaited()
    validate.assert_not_called()
    assert decline.await_args.kwargs["stage"] == "stale"
    assert _status(rid) == "expired"


@pytest.mark.asyncio
async def test_a_fresh_entry_reaches_the_entry_path(env):
    from signal_engine.engine import main

    rid = _queue_entry(age=5)
    with (
        patch.object(main, "_decline", AsyncMock()) as decline,
        patch.object(main, "_handle_entry", AsyncMock()) as entry,
        patch.object(
            main, "validate", return_value=ValidationResult(status=ValidationStatus.VALID)
        ),
    ):
        await OutboxDrain(main.handle_message).drain_once()
    entry.assert_awaited_once()
    decline.assert_not_awaited()
    assert entry.await_args.args[0].sig_id == _row(rid)["engine_sig_id"]
    assert _status(rid) == "consumed"


@pytest.mark.asyncio
@pytest.mark.usefixtures("instant_backoff")
async def test_a_stale_tp_exit_is_still_processed_and_sells_only_its_slice(env):
    """EXIT is exempt from staleness, and the position-safety path still sizes it to the position."""
    from signal_engine.engine import main

    rid = _queue_exit("TP1", 50.0, age=3600)
    exit_result = TradeResult(order_id="EXIT001", status=OrderStatus.SUCCESS, message="ok")
    with (
        patch(
            "signal_engine.engine.main.validate",
            return_value=ValidationResult(status=ValidationStatus.VALID),
        ),
        patch("signal_engine.engine.main.tracker", new_callable=tracker_mock) as tracker,
        patch("signal_engine.engine.main.risk_engine"),
        patch("signal_engine.engine.main.build_exit_order", return_value=MagicMock()) as build_exit,
        patch(
            "signal_engine.engine.main.send_order", new_callable=AsyncMock, return_value=exit_result
        ) as send,
        patch("signal_engine.engine.main.cancel_order", new_callable=AsyncMock, return_value=True),
        patch("signal_engine.engine.main.fetch_realised_pnl", new_callable=AsyncMock, return_value=1500.0),
        patch(
            "signal_engine.engine.main.fetch_order_status", new_callable=AsyncMock, return_value="complete"
        ),
        patch("signal_engine.engine.main.save"),
    ):
        pos = MagicMock()
        pos.symbol, pos.strategy, pos.exchange, pos.product = "TCS", "BREAKINGTRADE", "NSE", "MIS"
        pos.quantity, pos.entry_price, pos.tp, pos.sl_order_id = 100, 0.0, 0.0, ""
        pos.entry_time = datetime.now(UTC) - timedelta(hours=3)  # open before the exit was sent
        tracker.find_position.return_value = pos
        tracker._time_exit_active = False
        tracker._last_realised_pnl = 1000.0
        await OutboxDrain(main.handle_message).drain_once()
    send.assert_awaited_once()
    call = build_exit.call_args
    assert (call.kwargs["quantity"] if "quantity" in call.kwargs else call.args[2]) == 50
    tracker.unregister.assert_not_called()  # a partial exit keeps the position tracked
    assert _status(rid) == "consumed"


@pytest.mark.asyncio
@pytest.mark.parametrize("age", [3600, 2])
async def test_an_exit_for_a_symbol_the_engine_does_not_hold_sends_no_order(env, age):
    """Stale or fresh, an exit with no tracked position and nothing at the broker sells nothing."""
    from signal_engine.engine import main

    rid = _queue_exit("TP2", 100.0, age=age)
    with (
        patch(
            "signal_engine.engine.main.validate",
            return_value=ValidationResult(status=ValidationStatus.VALID),
        ),
        patch("signal_engine.engine.main.tracker", new_callable=tracker_mock),
        patch("signal_engine.engine.main.risk_engine"),
        patch.object(main, "_recover_position_from_broker", AsyncMock(return_value=None)),
        patch.object(main, "_decline", AsyncMock()),
        patch("signal_engine.engine.main.send_order", new_callable=AsyncMock) as send,
    ):
        await OutboxDrain(main.handle_message).drain_once()
    send.assert_not_awaited()
    assert _status(rid) == "consumed"  # the engine handled it; it chose to sell nothing


@pytest.mark.asyncio
async def test_a_stale_exit_sent_before_the_position_was_opened_is_refused_by_the_engine(env):
    """Position safety: a late exit that belongs to an earlier position of the same name must not
    close the new one. The drain still hands it over; the engine's own guard refuses it."""
    from signal_engine.engine import main

    _queue_exit("TP2", 100.0, age=3600)
    with (
        patch(
            "signal_engine.engine.main.validate",
            return_value=ValidationResult(status=ValidationStatus.VALID),
        ),
        patch("signal_engine.engine.main.tracker", new_callable=tracker_mock) as tracker,
        patch("signal_engine.engine.main.risk_engine"),
        patch.object(main, "_decline", AsyncMock()) as decline,
        patch("signal_engine.engine.main.send_order", new_callable=AsyncMock) as send,
    ):
        pos = MagicMock()
        pos.entry_time = datetime.now(UTC) - timedelta(minutes=10)  # opened AFTER the exit was sent
        tracker.find_position.return_value = pos
        tracker._time_exit_active = False
        await OutboxDrain(main.handle_message).drain_once()
    send.assert_not_awaited()
    assert decline.await_args.kwargs["stage"] == "late_exit"


@pytest.mark.asyncio
async def test_sandbox_entry_lifecycle_places_one_order_and_tracks_the_position(env):
    """Existing pipeline helpers: one signal in the outbox becomes one order, one tracked position,
    one ledger row carrying the outbox sig_id, and a second drain pass sends nothing more."""
    from signal_engine.engine import main

    rid = _queue_entry("BREAKINGTRADE-RI", "trade_signal_ri", age=3)
    order_result = TradeResult(order_id="123", status=OrderStatus.SUCCESS, message="ok")
    sl_r = TradeResult(order_id="SL001", status=OrderStatus.SUCCESS, message="ok")
    tp_r = TradeResult(order_id="TP001", status=OrderStatus.SUCCESS, message="ok")
    with (
        patch(
            "signal_engine.engine.main.validate",
            return_value=ValidationResult(status=ValidationStatus.VALID),
        ),
        patch("signal_engine.engine.main.risk_engine") as risk,
        patch(
            "signal_engine.engine.main.fetch_available_capital",
            new_callable=AsyncMock,
            return_value=200_000.0,
        ),
        patch(
            "signal_engine.engine.main.fetch_funds_available",
            new_callable=AsyncMock,
            return_value=1_000_000.0,
        ),
        patch("signal_engine.engine.main.adjust_qty_for_margin", new_callable=AsyncMock, return_value=50),
        patch("signal_engine.engine.main.build_order", return_value=MagicMock()),
        patch(
            "signal_engine.engine.main.send_order", new_callable=AsyncMock, return_value=order_result
        ) as send,
        patch(
            "signal_engine.engine.main.send_bracket_legs",
            new_callable=AsyncMock,
            return_value=(sl_r, tp_r),
        ),
        patch("signal_engine.engine.main.save") as save,
        patch("signal_engine.engine.main.tracker", new_callable=tracker_mock) as tracker,
    ):
        risk.check_exposure.return_value = True
        risk.max_open_positions = 3
        risk.effective_max_open_positions_for.return_value = 3
        risk.get_sizing_capital.return_value = 200_000.0
        risk.calculate_quantity.return_value = 50
        drain = OutboxDrain(main.handle_message)
        await drain.drain_once()
        await drain.drain_once()
    send.assert_awaited_once()
    tracker.register.assert_called_once()
    (signal, _order, _result) = save.call_args.args
    assert signal.strategy == "BREAKINGTRADE-RI"
    assert signal.sig_id == _row(rid)["engine_sig_id"]
    assert _status(rid) == "consumed"


# ---------------------------------------------------------------------------------------------
# the two gates
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_disabled_channel_declines_the_row_and_dispatches_nothing(env):
    env.phase = "live"  # intraday-breakingtrade-live is disabled in CHANNELS
    rid = _queue_entry()
    assert _row(rid)["engine_channel"] == "intraday-breakingtrade-live"
    handle = Recorder()
    await OutboxDrain(handle).drain_once()
    assert handle.calls == []
    assert _status(rid) == "declined"
    assert "disabled" in _row(rid)["engine_note"]
    assert _row(rid)["delivered"] == 0


@pytest.mark.asyncio
async def test_a_channel_missing_from_config_declines_the_row(env, monkeypatch):
    monkeypatch.setattr(
        ingest_outbox, "settings", SimpleNamespace(telegram_channels=(), stale_signal_seconds=LIMIT)
    )
    rid = _queue_entry()
    handle = Recorder()
    await OutboxDrain(handle).drain_once()
    assert handle.calls == [] and _status(rid) == "declined"


@pytest.mark.asyncio
async def test_the_watchlist_channel_gate_is_honoured_too(env):
    rid = _queue_entry("BREAKINGTRADE-WATCHLIST", "trade_signal_watchlist")
    handle = Recorder()
    await OutboxDrain(handle).drain_once()
    assert handle.calls == [] and _status(rid) == "declined"


@pytest.mark.asyncio
async def test_an_enabled_channel_is_traded_only_in_its_own_phase(env, monkeypatch):
    """The analyze channel is enabled, but OpenAlgo is in live mode: refused, and the refusal is
    written to the ledger like a Telegram phase mismatch."""
    monkeypatch.setattr(listener.mode_guard, "current_phase", AsyncMock(return_value="live"))
    rid = _queue_entry(age=2)
    handle = Recorder()
    await OutboxDrain(handle).drain_once()
    assert handle.calls == []
    assert _status(rid) == "declined"
    assert "ANALYZE channel but OpenAlgo is in LIVE mode" in _row(rid)["engine_note"]
    declined = (
        db._get_connection()
        .execute("SELECT message FROM trades WHERE status = ?", (db.DECLINED_STATUS,))
        .fetchall()
    )
    assert any("[channel_phase]" in r[0] for r in declined)


@pytest.mark.asyncio
async def test_an_enabled_channel_in_its_own_phase_is_dispatched(env):
    rid = _queue_entry(age=2)
    handle = Recorder()
    await OutboxDrain(handle).drain_once()
    assert len(handle.calls) == 1 and _status(rid) == "consumed"


# ---------------------------------------------------------------------------------------------
# historical rows, cutover
# ---------------------------------------------------------------------------------------------

_OLD_SCHEMA = """
CREATE TABLE outbox (
    created_at TEXT NOT NULL, kind TEXT NOT NULL, symbol TEXT, direction TEXT, scan TEXT,
    message TEXT NOT NULL, delivered INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_outbox_created ON outbox (created_at);
"""


def _old_db(path: str) -> dict:
    """A breakingtrade.db in the shape before the outbox: undelivered signals, delivered ones,
    and notification kinds. Returns the counts the tests assert on."""
    conn = sqlite3.connect(path)
    conn.executescript(_OLD_SCHEMA)
    rows = []
    for i in range(67):
        kind = ("trade_signal", "trade_signal_ri", "tp_hit", "trade_signal_watchlist")[i % 4]
        rows.append(
            (
                f"2026-11-2{i % 5} 10:{i % 60:02d}:00",
                kind,
                f"S{i}",
                "up",
                "Runaway",
                "BREAKINGTRADE LONG\nSymbol: S\nEntry: 1\nSL: 0.5\nTP: 2",
                0,
            )
        )
    rows += [
        ("2026-11-20 10:00:00", "trade_signal", "OK1", "up", "x", "m", 1),
        ("2026-11-20 10:01:00", "tp_hit", "OK2", "up", "TP1", "m", 1),
        ("2026-11-20 10:02:00", "health", None, None, None, "poller", 0),
        ("2026-11-20 10:03:00", "intraday_transition", "T", "up", "x", "m", 0),
    ]
    conn.executemany("INSERT INTO outbox VALUES (?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()
    return {"undelivered": 67, "delivered": 2, "other": 2}


@pytest.mark.asyncio
async def test_historical_undelivered_rows_are_expired_without_dispatch(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    counts = _old_db(path)
    monkeypatch.setattr(store, "_DB_PATH", path)
    monkeypatch.setattr(ingest_outbox, "DB_PATH", path)
    monkeypatch.setattr(
        ingest_outbox,
        "settings",
        SimpleNamespace(telegram_channels=CHANNELS, stale_signal_seconds=LIMIT),
    )
    with alerts._connect():  # the poller's first connection applies the schema
        pass
    with sqlite3.connect(path) as conn:
        by = dict(
            conn.execute("SELECT COALESCE(engine_status, 'none'), COUNT(*) FROM outbox GROUP BY 1")
        )
        note = conn.execute(
            "SELECT engine_note FROM outbox WHERE engine_status = 'expired'"
        ).fetchone()[0]
    assert by == {"expired": counts["undelivered"], "none": counts["delivered"] + counts["other"]}
    assert "never dispatched" in note
    handle = Recorder()
    assert await OutboxDrain(handle).drain_once() == 0
    assert handle.calls == []
    # idempotent: a second connection changes nothing
    with alerts._connect():
        pass
    with sqlite3.connect(path) as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM outbox WHERE engine_status = 'expired'").fetchone()[
                0
            ]
            == 67
        )


@pytest.mark.asyncio
async def test_a_row_created_before_the_cutover_is_never_dispatched_even_if_pending(env):
    rid = _queue_entry()
    _set(rid, created_at=(_now() - timedelta(days=5)).isoformat(sep=" "))  # before the cutover
    handle = Recorder()
    await OutboxDrain(handle).drain_once()
    assert handle.calls == []
    assert _status(rid) == "expired"
    assert "cutover" in _row(rid)["engine_note"]


# ---------------------------------------------------------------------------------------------
# atomic claim and duplicate prevention
# ---------------------------------------------------------------------------------------------


def test_concurrent_claims_have_exactly_one_winner(env):
    rid = _queue_entry()
    workers = 12
    barrier = threading.Barrier(workers)
    wins = []

    def work():
        barrier.wait()
        wins.append(ingest_outbox.claim(rid))

    threads = [threading.Thread(target=work) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert wins.count(True) == 1 and wins.count(False) == workers - 1
    assert _row(rid)["engine_attempts"] == 1


def _naive_claim(row_id: int, barrier: threading.Barrier) -> bool:
    """The defect: check, then write, with a gap between them and no status predicate."""
    conn = sqlite3.connect(ingest_outbox.DB_PATH, timeout=5)
    try:
        status = conn.execute(
            "SELECT engine_status FROM outbox WHERE rowid = ?", (row_id,)
        ).fetchone()[0]
        barrier.wait()  # every worker has now read 'pending'
        if status != "pending":
            return False
        conn.execute("UPDATE outbox SET engine_status = 'claimed' WHERE rowid = ?", (row_id,))
        conn.commit()
        return True
    finally:
        conn.close()


def test_the_claim_test_would_catch_a_check_then_write_claim(env):
    """Mutation check: the same barrier harness against a naive claim gives several winners, so a
    regression to that shape fails test_concurrent_claims_have_exactly_one_winner."""
    rid = _queue_entry()
    workers = 6
    barrier = threading.Barrier(workers)
    wins = []

    def work():
        with contextlib.suppress(sqlite3.OperationalError):
            wins.append(_naive_claim(rid, barrier))

    threads = [threading.Thread(target=work) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert wins.count(True) > 1


@pytest.mark.asyncio
async def test_two_drain_workers_never_dispatch_a_row_twice(env):
    ids = [_queue_entry(symbol=f"SYM{i}") for i in range(10)]
    handle = Recorder()
    a, b = OutboxDrain(handle), OutboxDrain(handle)
    await asyncio.gather(a.drain_once(), b.drain_once(), a.drain_once(), b.drain_once())
    texts = [t for t, _ in handle.calls]
    assert len(texts) == 10 and len(set(texts)) == 10
    assert {_status(i) for i in ids} == {"consumed"}


@pytest.mark.asyncio
async def test_a_consumed_row_is_not_dispatched_again(env):
    rid = _queue_entry()
    handle = Recorder()
    drain = OutboxDrain(handle)
    await drain.drain_once()
    await drain.drain_once()
    await OutboxDrain(handle).drain_once()
    assert len(handle.calls) == 1 and _status(rid) == "consumed"


def test_the_same_signal_in_the_same_minute_is_queued_once(env):
    first = alerts.record("trade_signal", "m", symbol="X", direction="up", scan="s", strategy="S")
    second = alerts.record("trade_signal", "m", symbol="X", direction="up", scan="s", strategy="S")
    with sqlite3.connect(ingest_outbox.DB_PATH) as conn:
        n = conn.execute("SELECT COUNT(*) FROM outbox WHERE kind = 'trade_signal'").fetchone()[0]
    assert first is True and second is False and n == 1


@pytest.mark.asyncio
async def test_a_pending_entry_whose_sig_id_is_in_the_ledger_is_not_dispatched(env):
    rid = _queue_entry()
    signal = parse(normalize(ingest_outbox.dispatch_text(_row(rid), is_exit=False)))
    db.save_declined(signal, stage="test", reason="already acted on")
    handle = Recorder()
    await OutboxDrain(handle).drain_once()
    assert handle.calls == [] and _status(rid) == "consumed"
    assert "ledger" in _row(rid)["engine_note"]


# ---------------------------------------------------------------------------------------------
# crash windows
# ---------------------------------------------------------------------------------------------


def _claim_and_die(rid: int, claimed_ago: float = 5) -> None:
    """Leave a row claimed with no owner, as a crashed engine run does."""
    assert ingest_outbox.claim(rid, now=datetime.now(UTC) - timedelta(seconds=claimed_ago))


class _Crash(BaseException):
    """The process dying: not an Exception, so no handler in the drain may swallow it."""


@pytest.mark.asyncio
async def test_crash_after_dispatch_before_the_consumed_mark_does_not_dispatch_twice(
    env, monkeypatch
):
    """The engine acted (the ledger holds the sig_id) and the process died before finish() ran."""
    rid = _queue_entry()
    handle = Recorder(write_ledger=True)
    assert ingest_outbox.claim(rid)  # the claim is written BEFORE the dispatch

    def die(*a, **k):
        raise _Crash

    with monkeypatch.context() as m:
        m.setattr(ingest_outbox, "finish", die)
        with pytest.raises(_Crash):
            await OutboxDrain(handle)._process({**_row(rid), "engine_attempts": 1})
    assert len(handle.calls) == 1
    assert _status(rid) == "claimed"  # what a dead process leaves behind

    restarted = Recorder(write_ledger=True)
    counts = await OutboxDrain(restarted).recover()
    assert counts["consumed"] == 1 and _status(rid) == "consumed"
    await OutboxDrain(restarted).drain_once()
    assert restarted.calls == []


@pytest.mark.asyncio
async def test_a_failed_consumed_mark_never_causes_a_second_dispatch(env, monkeypatch):
    """The mark fails without a crash: the claim is released, and the sig_id guard stops the retry."""
    rid = _queue_entry()
    handle = Recorder(write_ledger=True)
    real_finish = ingest_outbox.finish
    boom = {"on": True}

    def flaky(row_id, status, *a, **k):
        if boom["on"] and status == "consumed":
            raise sqlite3.OperationalError("disk I/O error")
        return real_finish(row_id, status, *a, **k)

    monkeypatch.setattr(ingest_outbox, "finish", flaky)
    assert ingest_outbox.claim(rid)
    await OutboxDrain(handle)._process({**_row(rid), "engine_attempts": 1})
    assert _status(rid) == "pending" and len(handle.calls) == 1
    boom["on"] = False
    await OutboxDrain(handle).drain_once()
    assert len(handle.calls) == 1 and _status(rid) == "consumed"


@pytest.mark.asyncio
async def test_crash_with_a_claimed_fresh_entry_not_in_the_ledger_is_never_redispatched(env):
    # Changed: this used to release the entry and dispatch it again. A claimed entry may have
    # sent its order before the dead run wrote the ledger, so it is now unconfirmed.
    rid = _queue_entry(age=5)
    _claim_and_die(rid)
    assert _status(rid) == "claimed"
    handle = Recorder()
    drain = OutboxDrain(handle)
    counts = await drain.recover()
    assert counts["unconfirmed"] == 1 and counts["pending"] == 0
    assert _status(rid) == "unconfirmed"
    await drain.drain_once()
    await drain.drain_once()
    assert handle.calls == [] and _status(rid) == "unconfirmed"


@pytest.mark.asyncio
async def test_a_claimed_stale_entry_not_in_the_ledger_is_unconfirmed_not_dispatched(env):
    # Changed from "expired": a stale claimed entry may still have been sent while it was fresh.
    rid = _queue_entry(age=LIMIT + 300)
    _claim_and_die(rid)
    handle = Recorder()
    counts = await OutboxDrain(handle).recover()
    assert counts["unconfirmed"] == 1 and _status(rid) == "unconfirmed" and handle.calls == []


@pytest.mark.asyncio
async def test_a_claimed_exit_the_ledger_already_shows_is_consumed_not_repeated(env):
    rid = _queue_exit("TP1", 50.0)
    _claim_and_die(rid, claimed_ago=30)
    db.save_tracker_exit(
        strategy="BREAKINGTRADE",
        symbol="TCS",
        entry=1,
        sl=1,
        tp=1,
        quantity=5,
        exit_price=1.0,
        pnl=0.0,
        exit_types=["TP1"],
    )
    handle = Recorder()
    counts = await OutboxDrain(handle).recover()
    assert counts["consumed"] == 1 and handle.calls == []


@pytest.mark.asyncio
async def test_a_claimed_full_exit_with_no_ledger_trace_is_unconfirmed_not_repeated(env, logged):
    """No durable proof the dead run stopped before the order step: fail closed."""
    rid = _queue_exit("TP2", 100.0)
    _claim_and_die(rid)
    handle = Recorder()
    drain = OutboxDrain(handle)
    counts = await drain.recover()
    assert counts["unconfirmed"] == 1 and counts["pending"] == 0
    await drain.drain_once()
    assert handle.calls == [] and _status(rid) == "unconfirmed"
    assert logged.has("EXIT UNCONFIRMED", level="CRITICAL")


@pytest.mark.asyncio
async def test_a_claimed_partial_exit_with_no_ledger_trace_is_never_repeated(env, logged):
    rid = _queue_exit("TP1", 50.0)
    _claim_and_die(rid)
    handle = Recorder()
    drain = OutboxDrain(handle)
    assert (await drain.recover())["unconfirmed"] == 1
    await drain.drain_once()
    assert handle.calls == [] and _status(rid) == "unconfirmed"
    assert logged.has("PARTIAL EXIT UNCONFIRMED", level="CRITICAL")
    # and the poller does not queue that level again either
    assert tp_watch._last_level_hit("TCS", "2026-01-01 00:00:00", "BREAKINGTRADE") == "TP1"


# ---------------------------------------------------------------------------------------------
# retry
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_entry_dispatch_is_released_and_retried_until_it_succeeds(env):
    rid = _queue_entry(age=1)
    handle = Recorder(fail_times=2)
    drain = OutboxDrain(handle)
    await drain.drain_once()
    assert _status(rid) == "pending"
    await drain.drain_once()
    assert _status(rid) == "pending"
    await drain.drain_once()
    assert _status(rid) == "consumed" and len(handle.calls) == 3
    assert _row(rid)["engine_attempts"] == 3


@pytest.mark.asyncio
async def test_a_failing_entry_expires_once_it_goes_stale(env):
    rid = _queue_entry(age=LIMIT + 5)
    handle = Recorder(fail_times=99)
    await OutboxDrain(handle).drain_once()
    assert _status(rid) == "expired"


@pytest.mark.asyncio
async def test_an_exit_that_keeps_failing_is_retried_then_failed_loudly(env, logged):
    rid = _queue_exit("TP2", 100.0)
    handle = Recorder(fail_times=99)
    drain = OutboxDrain(handle, exit_max_attempts=3)
    for _ in range(5):
        await drain.drain_once()
    assert len(handle.calls) == 3
    assert _status(rid) == "failed"
    assert logged.has("EXIT NOT DISPATCHED after 3 attempts", level="CRITICAL")


@pytest.mark.asyncio
async def test_an_exit_retry_does_not_sell_a_second_slice_when_the_first_attempt_got_through(env):
    rid = _queue_exit("TP1", 50.0)

    async def partly_worked(text):
        db.save_tracker_exit(
            strategy="BREAKINGTRADE",
            symbol="TCS",
            entry=1,
            sl=1,
            tp=1,
            quantity=5,
            exit_price=1.0,
            pnl=0.0,
            exit_types=["TP1"],
        )
        raise RuntimeError("raised after the exit was booked")

    drain = OutboxDrain(partly_worked)
    await drain.drain_once()
    assert _status(rid) == "consumed"  # the SUCCESS ledger row settles it at once
    handle = Recorder()
    await OutboxDrain(handle).drain_once()
    assert handle.calls == [] and _status(rid) == "consumed"


# ---------------------------------------------------------------------------------------------
# the running task and startup wiring
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_drains_in_the_background_and_stops_on_cancel(env):
    rid = _queue_entry(age=1)
    handle = Recorder()
    task = asyncio.create_task(OutboxDrain(handle, poll_seconds=0.02).run())
    for _ in range(100):
        if _status(rid) == "consumed":
            break
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _status(rid) == "consumed" and len(handle.calls) == 1


@pytest.mark.asyncio
async def test_the_engine_starts_the_drain_beside_the_listener_and_stops_it(monkeypatch):
    from signal_engine.engine import startup

    started = []

    async def fake_listener(handle):
        await asyncio.sleep(30)

    def fake_start(handle):
        task = asyncio.create_task(asyncio.sleep(30))
        started.append((handle, task))
        return task

    monkeypatch.setattr(startup, "start_listener", fake_listener)
    monkeypatch.setattr(startup.ingest_outbox, "start", fake_start)
    shutdown = asyncio.Event()
    handle = AsyncMock()
    runner = asyncio.create_task(startup._serve_until_shutdown(handle, shutdown))
    await asyncio.sleep(0.05)
    assert started and started[0][0] is handle
    shutdown.set()
    await asyncio.wait_for(runner, timeout=2)
    await asyncio.sleep(0)
    assert started[0][1].cancelled()


# ---------------------------------------------------------------------------------------------
# migration
# ---------------------------------------------------------------------------------------------


def _migration():
    spec = importlib.util.spec_from_file_location(
        "migrate_breakingtrade_outbox", REPO / "upgrade" / "migrate_breakingtrade_outbox.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_migration_is_registered_in_migrate_all():
    text = (REPO / "upgrade" / "migrate_all.py").read_text()
    assert '"migrate_breakingtrade_outbox.py"' in text


def test_migration_status_changes_nothing_and_apply_is_idempotent(tmp_path, capsys):
    path = str(tmp_path / "copy.db")
    _old_db(path)
    mig = _migration()
    before = Path(path).read_bytes()
    assert mig.run(path, status_only=True) == 0
    assert "undelivered signal rows to expire: 67" in capsys.readouterr().out
    assert Path(path).read_bytes() == before

    assert mig.run(path) == 0
    assert "expired 67 undelivered row(s)" in capsys.readouterr().out
    with sqlite3.connect(path) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(outbox)")}
        statuses = dict(
            conn.execute("SELECT COALESCE(engine_status, 'none'), COUNT(*) FROM outbox GROUP BY 1")
        )
        delivered_untouched = conn.execute(
            "SELECT COUNT(*) FROM outbox WHERE delivered = 1 AND engine_status IS NULL"
        ).fetchone()[0]
    assert {n for n, _ in ingest_outbox.OUTBOX_COLUMNS} <= cols
    assert statuses == {"expired": 67, "none": 4}
    assert delivered_untouched == 2

    snapshot = Path(path).read_bytes()
    assert mig.run(path) == 0
    assert "added columns none" in capsys.readouterr().out
    assert Path(path).read_bytes() == snapshot  # a re-run writes nothing


def test_migration_and_the_poller_connection_reach_the_same_schema(tmp_path, monkeypatch):
    a, b = str(tmp_path / "a.db"), str(tmp_path / "b.db")
    _old_db(a)
    _old_db(b)
    _migration().run(a)
    monkeypatch.setattr(store, "_DB_PATH", b)
    with alerts._connect():
        pass

    def shape(path):
        with sqlite3.connect(path) as conn:
            return (
                sorted(
                    r[1]
                    for r in conn.execute("PRAGMA table_info(outbox)")
                    if r[1].startswith("engine_")
                ),
                sorted(
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE name LIKE '%engine%'"
                    )
                ),
                dict(
                    conn.execute(
                        "SELECT COALESCE(engine_status, 'none'), COUNT(*) FROM outbox GROUP BY 1"
                    )
                ),
            )

    assert shape(a) == shape(b)


def test_migration_on_a_missing_database_does_nothing(tmp_path, capsys):
    assert _migration().run(str(tmp_path / "none.db")) == 0
    assert "not found" in capsys.readouterr().out


# ---------------------------------------------------------------------------------------------
# review fixes: start-up retry, exit evidence, cutover order, claim owner, sig_id, old poller rows
# ---------------------------------------------------------------------------------------------


def _fast(handle, **kw):
    return OutboxDrain(handle, poll_seconds=0.01, **kw)


async def _until(predicate, tries=200):
    for _ in range(tries):
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


async def _stop(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_a_prepare_failure_is_retried_and_rows_are_then_dispatched(env, monkeypatch, logged):
    rid = _queue_entry(age=1)
    real = ingest_outbox.prepare
    calls = []

    def flaky(path=None):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(path)

    monkeypatch.setattr(ingest_outbox, "prepare", flaky)
    handle = Recorder()
    task = asyncio.create_task(_fast(handle).run())
    assert await _until(lambda: _status(rid) == "consumed")
    assert not task.done() and len(calls) == 2 and len(handle.calls) == 1
    await _stop(task)


@pytest.mark.asyncio
async def test_a_recover_failure_is_retried_and_rows_are_then_dispatched(env, monkeypatch):
    rid = _queue_entry(age=1)
    real = OutboxDrain.recover
    calls = []

    async def flaky(self):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return await real(self)

    monkeypatch.setattr(OutboxDrain, "recover", flaky)
    handle = Recorder()
    task = asyncio.create_task(_fast(handle).run())
    assert await _until(lambda: _status(rid) == "consumed")
    assert not task.done() and len(calls) == 2
    await _stop(task)


@pytest.mark.asyncio
async def test_repeated_start_up_failure_logs_critical_and_never_ends_the_task(
    env, monkeypatch, logged
):
    def broken(path=None):
        raise RuntimeError("alerts table missing")

    monkeypatch.setattr(ingest_outbox, "prepare", broken)
    task = asyncio.create_task(_fast(Recorder()).run())
    assert await _until(lambda: logged.has("cannot start after", level="CRITICAL"))
    assert not task.done()
    await _stop(task)


@pytest.mark.asyncio
async def test_a_drain_pass_that_raises_does_not_stop_the_loop(env, monkeypatch):
    rid = _queue_entry(age=1)
    real = OutboxDrain.drain_once
    calls = []

    async def flaky(self):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("one bad pass")
        return await real(self)

    monkeypatch.setattr(OutboxDrain, "drain_once", flaky)
    task = asyncio.create_task(_fast(Recorder()).run())
    assert await _until(lambda: _status(rid) == "consumed")
    await _stop(task)


def _book_exit(level: str, status: str):
    """Write one EXIT ledger row of the given status and TP level, as the engine does."""
    signal = parse(
        normalize(
            f"BREAKINGTRADE EXIT\nSymbol: TCS\nEntry: 0.0\nSL: 0.0\nTP: 1.0\nTPLevel: {level}\n"
            "ExitQtyPct: 50.0"
        )
    )
    if status == "DECLINED":
        db.save_declined(signal, stage="test", reason="declined exit")
        return
    db.save_tracker_exit(
        strategy="BREAKINGTRADE",
        symbol="TCS",
        entry=1,
        sl=1,
        tp=1,
        quantity=5,
        exit_price=1.0,
        pnl=0.0,
        exit_types=[level],
    )


@pytest.mark.asyncio
async def test_a_declined_exit_row_does_not_mark_a_claimed_exit_consumed(env):
    rid = _queue_exit("TP1", 50.0)
    _claim_and_die(rid, claimed_ago=30)
    with db._get_connection() as conn:
        conn.execute("DELETE FROM trades")
    # DECLINED rows are written with direction EXIT by the engine's refusal paths
    signal = parse(normalize(_row(rid)["message"]))
    db.save_declined(signal, stage="test", reason="refused")
    assert (
        db._get_connection()
        .execute("SELECT COUNT(*) FROM trades WHERE direction = 'EXIT' AND status = 'DECLINED'")
        .fetchone()[0]
        == 1
    )
    counts = await OutboxDrain(Recorder()).recover()
    assert counts["consumed"] == 0 and counts["unconfirmed"] == 1  # partial: not repeated


@pytest.mark.asyncio
async def test_another_levels_exit_does_not_mark_this_exit_consumed(env):
    rid = _queue_exit("TP2", 100.0)
    _claim_and_die(rid, claimed_ago=30)
    _book_exit("TP1", "SUCCESS")  # a different slice, written after the claim
    handle = Recorder()
    drain = OutboxDrain(handle)
    counts = await drain.recover()
    assert counts["consumed"] == 0 and counts["unconfirmed"] == 1  # not consumed by TP1's row
    await drain.drain_once()
    assert handle.calls == [] and _status(rid) == "unconfirmed"  # and never repeated blind


@pytest.mark.asyncio
async def test_the_same_levels_successful_exit_still_marks_it_consumed(env):
    rid = _queue_exit("TP1", 50.0)
    _claim_and_die(rid, claimed_ago=30)
    _book_exit("TP1", "SUCCESS")
    assert (await OutboxDrain(Recorder()).recover())["consumed"] == 1


@pytest.mark.asyncio
async def test_a_first_ever_signal_is_not_older_than_the_cutover(tmp_path, monkeypatch):
    """The schema (and the cutover) must exist before created_at is stamped."""
    path = str(tmp_path / "bt.db")
    monkeypatch.setattr(store, "_DB_PATH", path)
    monkeypatch.setattr(ingest_outbox, "DB_PATH", path)
    monkeypatch.setattr(alerts, "_current_phase", lambda: "analyze")
    monkeypatch.setattr(
        ingest_outbox,
        "settings",
        SimpleNamespace(telegram_channels=CHANNELS, stale_signal_seconds=LIMIT),
    )
    conn = sqlite3.connect(path)
    conn.executescript(alerts._SCHEMA)  # an old database: no outbox schema, no cutover
    conn.close()
    seen = []

    class SpyDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            with sqlite3.connect(path) as c:
                has = c.execute("SELECT 1 FROM sqlite_master WHERE name = 'outbox_meta'").fetchone()
                seen.append(bool(has and ingest_outbox.get_cutover(c)))
            return super().now(tz)

    monkeypatch.setattr(alerts, "datetime", SpyDatetime)
    assert alerts.record(
        "trade_signal",
        alerts.build_trade_signal_message(_plan(), "BREAKINGTRADE", "Runaway"),
        symbol="TCS",
        direction="up",
        scan="Runaway",
        strategy="BREAKINGTRADE",
    )
    assert seen and seen[-1] is True
    monkeypatch.undo()


@pytest.mark.asyncio
async def test_a_row_expired_by_the_cutover_guard_is_logged_as_a_warning(env, logged):
    rid = _queue_entry()
    _set(rid, created_at=(_now() - timedelta(days=5)).isoformat(sep=" "))
    await OutboxDrain(Recorder()).drain_once()
    assert _status(rid) == "expired"
    assert logged.has("before the cutover", level="WARNING")


def test_a_claim_records_the_owning_run(env):
    rid = _queue_entry()
    assert ingest_outbox.claim(rid)
    assert _row(rid)["engine_owner"] == ingest_outbox.RUN_ID
    assert ingest_outbox.owner_alive(ingest_outbox.RUN_ID)
    assert not ingest_outbox.owner_alive("999999:1")
    assert not ingest_outbox.owner_alive(None)


@pytest.mark.asyncio
async def test_a_claim_held_by_another_live_engine_is_not_released(env, monkeypatch):
    rid = _queue_entry()
    assert ingest_outbox.claim(rid, owner="4242:777")
    monkeypatch.setattr(ingest_outbox, "owner_alive", lambda owner: True)
    counts = await OutboxDrain(Recorder()).recover()
    assert sum(counts.values()) == 0 and _status(rid) == "claimed"


@pytest.mark.asyncio
async def test_a_claim_held_by_a_dead_engine_is_recovered(env, monkeypatch):
    rid = _queue_entry()
    assert ingest_outbox.claim(rid, owner="4242:777")
    monkeypatch.setattr(ingest_outbox, "owner_alive", lambda owner: False)
    assert (await OutboxDrain(Recorder()).recover())["unconfirmed"] == 1  # was "pending"


@pytest.mark.asyncio
async def test_a_very_old_claim_is_recovered_even_if_the_owner_looks_alive(env, monkeypatch):
    rid = _queue_exit("TP2", 100.0)
    old = datetime.now(UTC) - timedelta(seconds=ingest_outbox.CLAIM_MAX_AGE_SECONDS + 600)
    assert ingest_outbox.claim(rid, now=old, owner="4242:777")
    monkeypatch.setattr(ingest_outbox, "owner_alive", lambda owner: True)
    assert (await OutboxDrain(Recorder()).recover())["unconfirmed"] == 1


@pytest.mark.asyncio
async def test_a_phase_decline_ledger_row_carries_the_sig_id(env, monkeypatch):
    monkeypatch.setattr(listener.mode_guard, "current_phase", AsyncMock(return_value="live"))
    rid = _queue_entry(age=2)
    sig = _row(rid)["engine_sig_id"]
    await OutboxDrain(Recorder()).drain_once()
    assert _status(rid) == "declined"
    assert db.sig_id_exists(sig)


def _old_poller_row(kind, strategy, age, delivered=0, scan="Runaway"):
    created = (_now() - timedelta(seconds=age)).isoformat(sep=" ")
    msg = (
        alerts.build_trade_signal_message(_plan(), strategy, scan)
        if kind != "tp_hit"
        else "\n".join(
            [
                f"{strategy} EXIT",
                "Symbol: TCS",
                "Entry: 0.0",
                "SL: 0.0",
                "TP: 1.0",
                "TPLevel: TP1",
                "ExitQtyPct: 50.0",
            ]
        )
    )
    with sqlite3.connect(ingest_outbox.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO outbox (created_at, kind, symbol, direction, scan, message, delivered, "
            "strategy) VALUES (?, ?, 'TCS', 'up', ?, ?, ?, ?)",
            (created, kind, scan, msg, delivered, strategy),
        )
    return _last_id()


@pytest.mark.asyncio
async def test_a_fresh_entry_from_an_old_poller_is_adopted_and_dispatched(env):
    rid = _old_poller_row("trade_signal", "BREAKINGTRADE", age=5)
    assert _row(rid)["engine_status"] is None
    handle = Recorder()
    await OutboxDrain(handle).drain_once()
    assert len(handle.calls) == 1 and _status(rid) == "consumed"
    assert _row(rid)["engine_channel"] == "intraday-breakingtrade-analyze"


@pytest.mark.asyncio
async def test_an_old_entry_from_an_old_poller_is_expired_with_a_warning(env, logged):
    rid = _old_poller_row("trade_signal", "BREAKINGTRADE", age=600)
    handle = Recorder()
    await OutboxDrain(handle).drain_once()
    assert handle.calls == [] and _status(rid) == "expired"
    assert logged.has("old poller", level="WARNING")


@pytest.mark.asyncio
async def test_an_old_exit_from_an_old_poller_is_still_dispatched(env):
    rid = _old_poller_row("tp_hit", "BREAKINGTRADE-RI", age=3600)
    handle = Recorder()
    await OutboxDrain(handle).drain_once()
    assert len(handle.calls) == 1 and _status(rid) == "consumed"
    assert _row(rid)["engine_channel"] == "intraday-breakingtrade-ri-analyze"


@pytest.mark.asyncio
async def test_a_telegram_delivered_row_from_an_old_poller_is_left_alone(env):
    rid = _old_poller_row("trade_signal", "BREAKINGTRADE", age=5, delivered=1)
    handle = Recorder()
    await OutboxDrain(handle).drain_once()
    assert handle.calls == [] and _row(rid)["engine_status"] is None


def test_the_migration_adds_the_owner_column_idempotently(tmp_path, capsys):
    path = str(tmp_path / "bt.db")
    conn = sqlite3.connect(path)
    conn.executescript(_OLD_SCHEMA)
    conn.close()
    migration = _migration()
    assert migration.run(path) == 0
    assert migration.run(path) == 0
    with sqlite3.connect(path) as c:
        assert "engine_owner" in {r[1] for r in c.execute("PRAGMA table_info(outbox)")}


# ---------------------------------------------------------------------------------------------
# exit retry integrity, run through the REAL main.dispatch_signal and the REAL validator
# ---------------------------------------------------------------------------------------------


@pytest.fixture
def real_exit(env, monkeypatch):
    """Real handle_message -> dispatch_signal -> validate -> _handle_exit.

    Only the broker and order layer is patched (below the validator). build_exit_order is the
    first call after the exit qty is decided, so making it raise means no order and no ledger row.
    """
    from signal_engine.engine import main
    from signal_engine.intake import validator

    validator._recent_signals.clear()
    pos = MagicMock()
    pos.symbol, pos.strategy, pos.exchange, pos.product = "TCS", "BREAKINGTRADE", "NSE", "MIS"
    pos.quantity, pos.entry_price, pos.tp, pos.sl_order_id = 100, 0.0, 0.0, ""
    pos.entry_time = datetime.now(UTC) - timedelta(hours=3)
    ok = TradeResult(order_id="EXIT001", status=OrderStatus.SUCCESS, message="ok")
    # broker: what the position book says this strategy holds (None = unreadable). A sent order
    # flattens it. post_raises: how many calls to fetch_order_fill_price raise AFTER the order.
    # pending: the broker ACCEPTS the order but does not fill it yet, so the position book keeps
    # the quantity and the order book shows the SELL as open. book: the day's orders as the
    # broker lists them (None = unreadable). tracked: whether the engine still tracks the position.
    # sweep_raises: calls to the post-exit protective sweep that raise AFTER the exit was booked.
    state = SimpleNamespace(
        builds=Counter(),
        raises=1,
        orders=[],
        pos=pos,
        tracker=None,
        broker=100,
        post_raises=0,
        pending=False,
        book=[],
        tracked=True,
        sweep_raises=0,
        symbol="TCS",
        send_raises=0,
        send_calls=0,
        book_raises=0,
    )

    def build_exit(**kw):
        state.builds[kw["symbol"]] += 1
        state.symbol = kw["symbol"]
        if state.builds[kw["symbol"]] <= state.raises:
            raise RuntimeError("order layer unavailable")
        return MagicMock()

    async def send(*args, **kwargs):
        state.send_calls += 1
        if state.send_raises > 0:
            state.send_raises -= 1
            raise RuntimeError("order function raised")
        state.orders.append(args)
        if not state.pending and state.broker:
            state.broker = 0
        if state.book is not None:
            state.book.append(
                {
                    "orderid": f"EXIT{len(state.orders):03d}",
                    "symbol": state.symbol,
                    "action": "SELL",
                    "quantity": 100,
                    "strategy": "BREAKINGTRADE",
                    "order_status": "open" if state.pending else "complete",
                    "timestamp": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
                }
            )
        return ok

    async def orderbook(*args, **kwargs):
        return None if state.book is None else list(state.book)

    from signal_engine.engine import main as _main

    real_sweep = _main._sweep_protective_orders

    async def sweep(*args, **kwargs):
        # Only the sweep AFTER the exit order raises; the one before it runs for real.
        if state.sweep_raises > 0 and state.orders:
            state.sweep_raises -= 1
            raise RuntimeError("protective order sweep failed after the exit was booked")
        return await real_sweep(*args, **kwargs)

    async def fill_price(*args, **kwargs):
        if state.post_raises > 0:
            state.post_raises -= 1
            raise RuntimeError("order book unavailable after the order")
        return None

    async def broker_position(*args, **kwargs):
        return state.broker

    def save(signal, order, result):
        db.save_tracker_exit(
            strategy=signal.strategy,
            symbol=signal.symbol,
            entry=1,
            sl=1,
            tp=1,
            quantity=50,
            exit_price=1.0,
            pnl=0.0,
            exit_types=[signal.tp_level or "EXIT"],
        )

    with (
        patch("signal_engine.engine.main.tracker", new_callable=tracker_mock) as tracker,
        patch("signal_engine.engine.main.risk_engine"),
        patch("signal_engine.engine.main.build_exit_order", side_effect=build_exit),
        patch("signal_engine.engine.main.send_order", side_effect=send),
        patch("signal_engine.engine.main.cancel_order", new_callable=AsyncMock, return_value=True),
        patch("signal_engine.engine.main.fetch_realised_pnl", new_callable=AsyncMock, return_value=1.0),
        patch(
            "signal_engine.engine.main.fetch_order_status", new_callable=AsyncMock, return_value="complete"
        ),
        patch("signal_engine.engine.main.fetch_order_fill_price", side_effect=fill_price),
        patch("signal_engine.engine.main.fetch_orderbook", side_effect=orderbook),
        patch("signal_engine.engine.main._sweep_protective_orders", side_effect=sweep),
        patch("signal_engine.engine.main.save", side_effect=save),
    ):

        def find_position(symbol, strategy):
            if not state.tracked:
                return None
            held = MagicMock()
            held.__dict__.update(pos.__dict__)
            held.symbol, held.strategy = symbol, strategy
            held.exchange, held.product, held.quantity = "NSE", "MIS", 100
            held.entry_price, held.tp, held.sl_order_id = 0.0, 0.0, ""
            held.direction = Direction.LONG
            held.exit_types = []  # a real TrackedPosition carries a list
            held.entry_time = pos.entry_time
            return held

        async def book_close(held, *, exit_types, **kw):
            # What the real tracker does for a full close: the authoritative EXIT ledger row.
            if state.book_raises > 0:
                state.book_raises -= 1
                raise RuntimeError("booking the close failed after the fill")
            db.save_tracker_exit(
                strategy=held.strategy,
                symbol=held.symbol,
                entry=1,
                sl=1,
                tp=1,
                quantity=100,
                exit_price=1.0,
                pnl=0.0,
                exit_types=exit_types,
            )

        tracker.find_position.side_effect = find_position
        tracker.book_close.side_effect = book_close
        tracker.fetch_own_position_proven.side_effect = broker_position
        tracker.fetch_own_position.side_effect = broker_position
        tracker._time_exit_active = False
        tracker._last_realised_pnl = 1000.0
        state.tracker = tracker
        state.handle = main.handle_message
        yield state
    validator._recent_signals.clear()


def _exits_in_ledger() -> int:
    return (
        db._get_connection()
        .execute("SELECT COUNT(*) FROM trades WHERE direction = 'EXIT' AND status = 'SUCCESS'")
        .fetchone()[0]
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("instant_backoff")
async def test_a_full_exit_that_raised_before_any_order_is_retried_and_sells_once(env, real_exit):
    rid = _queue_exit("TP2", 100.0)
    drain = OutboxDrain(real_exit.handle)
    await drain.drain_once()
    assert _status(rid) == "pending"  # not consumed: nothing was sold
    assert real_exit.orders == [] and _exits_in_ledger() == 0
    real_exit.tracker.unregister.assert_not_called()  # not recorded closed
    await drain.drain_once()
    assert len(real_exit.orders) == 1
    assert _exits_in_ledger() == 1 and _status(rid) == "consumed"
    real_exit.tracker.unregister.assert_called_once()
    await drain.drain_once()
    assert len(real_exit.orders) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("instant_backoff")
async def test_a_retry_is_never_consumed_because_the_validator_said_ignored(env, real_exit):
    """The first attempt leaves the validator's duplicate key behind. The retry must not meet it."""
    from signal_engine.intake import validator

    rid = _queue_exit("TP2", 100.0)
    drain = OutboxDrain(real_exit.handle)
    await drain.drain_once()
    # The proven pre-send failure clears the key it left behind, so the retry is not IGNORED.
    assert ("BREAKINGTRADE", "TCS", "EXIT", "TP2") not in validator._recent_signals
    await drain.drain_once()
    declined = (
        db._get_connection()
        .execute("SELECT COUNT(*) FROM trades WHERE status = 'DECLINED' AND direction = 'EXIT'")
        .fetchone()[0]
    )
    assert declined == 0 and len(real_exit.orders) == 1 and _status(rid) == "consumed"


@pytest.mark.asyncio
@pytest.mark.usefixtures("instant_backoff")
async def test_a_partial_exit_that_raised_with_no_ledger_row_ends_unconfirmed_never_repeated(
    env, real_exit, logged
):
    rid = _queue_exit("TP1", 50.0)
    drain = OutboxDrain(real_exit.handle)
    await drain.drain_once()
    assert _status(rid) == "unconfirmed"
    assert logged.has("PARTIAL EXIT UNCONFIRMED", level="CRITICAL")
    for _ in range(3):
        await drain.drain_once()
    assert (
        real_exit.builds["TCS"] == 1 and real_exit.orders == []
    )  # one failed build, no second try
    assert _exits_in_ledger() == 0
    real_exit.tracker.unregister.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("instant_backoff")
async def test_no_sell_is_repeated_across_a_restart_between_the_failure_and_the_retry(
    env, real_exit
):
    full = _queue_exit("TP2", 100.0)
    partial = _queue_exit("TP1", 50.0, symbol="INFY")
    await OutboxDrain(real_exit.handle).drain_once()
    assert _status(full) == "pending" and _status(partial) == "unconfirmed"
    # The engine restarts: a new drain recovers claims, then runs again. The pre-send failure
    # left the full exit PENDING (not claimed), so it is retried and sells once.
    restarted = OutboxDrain(real_exit.handle)
    await restarted.recover()
    for _ in range(3):
        await restarted.drain_once()
    assert _status(full) == "consumed" and _status(partial) == "unconfirmed"
    assert len(real_exit.orders) == 1 and _exits_in_ledger() == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("instant_backoff")
async def test_a_full_exit_claimed_by_a_dead_run_after_a_raise_is_unconfirmed_and_never_sells(
    env, real_exit, logged
):
    rid = _queue_exit("TP2", 100.0)
    await OutboxDrain(real_exit.handle).drain_once()  # pre-send raise, row back to pending
    assert ingest_outbox.claim(rid, now=datetime.now(UTC) - timedelta(seconds=5))  # then dies
    restarted = OutboxDrain(real_exit.handle)
    assert (await restarted.recover())["unconfirmed"] == 1
    await restarted.drain_once()
    await restarted.drain_once()
    assert real_exit.orders == [] and real_exit.send_calls == 0
    assert _status(rid) == "unconfirmed" and logged.has("EXIT UNCONFIRMED", level="CRITICAL")


@pytest.mark.asyncio
@pytest.mark.usefixtures("instant_backoff")
async def test_a_levelled_full_exit_that_keeps_raising_reaches_the_attempt_cap(
    env, real_exit, logged
):
    real_exit.raises = 99
    rid = _queue_exit("TP2", 100.0)
    drain = OutboxDrain(real_exit.handle, exit_max_attempts=3)
    for _ in range(6):
        await drain.drain_once()
    assert real_exit.builds["TCS"] == 3 and _row(rid)["engine_attempts"] == 3
    assert _status(rid) == "failed"
    assert logged.has("EXIT NOT DISPATCHED after 3 attempts", level="CRITICAL")
    assert real_exit.orders == [] and _exits_in_ledger() == 0
    real_exit.tracker.unregister.assert_not_called()


def test_forget_duplicate_clears_exactly_the_key_the_validator_records():
    from signal_engine.intake import validator

    validator._recent_signals.clear()
    signal = parse(
        normalize("BREAKINGTRADE EXIT\nSymbol: TCS\nEntry: 0.0\nSL: 0.0\nTP: 1.0\nTPLevel: TP2")
    )
    assert validator.validate(signal).status == ValidationStatus.VALID
    assert validator.validate(signal).status == ValidationStatus.IGNORED
    validator.forget_duplicate(signal)
    assert validator._recent_signals == {}
    assert validator.validate(signal).status == ValidationStatus.VALID
    validator._recent_signals.clear()


# -- an exit is retried only when it provably failed BEFORE any order was sent ----------------


def _sells(state) -> int:
    return len(state.orders)


async def _passes(drain, n=4):
    for _ in range(n):
        await drain.drain_once()


#: scenario -> knobs on the real_exit fixture. Every one reaches or passes the order step.
POST_SEND = {
    "send_order raises": {"send_raises": 1},
    "accepted, then the fill-price read raises": {"post_raises": 1},
    "pending order with a lagging book, then a raise": {"post_raises": 1, "pending": True},
    "filled, then booking the close raises": {"book_raises": 1},
}


@pytest.mark.asyncio
@pytest.mark.usefixtures("instant_backoff")
@pytest.mark.parametrize("scenario", sorted(POST_SEND))
async def test_a_failure_at_or_after_send_order_sends_once_and_ends_unconfirmed(
    env, real_exit, logged, scenario
):
    real_exit.raises = 0
    for knob, value in POST_SEND[scenario].items():
        setattr(real_exit, knob, value)
    rid = _queue_exit("TP2", 100.0)
    drain = OutboxDrain(real_exit.handle)
    await _passes(drain)
    assert real_exit.send_calls == 1 and _status(rid) == "unconfirmed"
    assert _exits_in_ledger() == 0
    assert logged.has("EXIT UNCONFIRMED", level="CRITICAL")
    # a restart, then more passes: still never a second order
    restarted = OutboxDrain(real_exit.handle)
    await restarted.recover()
    await _passes(restarted)
    assert real_exit.send_calls == 1 and _status(rid) == "unconfirmed"
    # and tp_watch counts the level as sent, so it is not queued again
    assert tp_watch._last_level_hit("TCS", "2026-01-01 00:00:00", "BREAKINGTRADE") == "TP2"
    assert tp_watch._next_level("TP2") is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("instant_backoff")
async def test_the_critical_log_names_the_exit_and_the_position(env, real_exit, logged):
    real_exit.raises, real_exit.post_raises = 0, 1
    rid = _queue_exit("TP2", 100.0)
    await OutboxDrain(real_exit.handle).drain_once()
    line = next(m for m in logged.messages("CRITICAL") if "EXIT UNCONFIRMED" in m)
    for field in (
        "strategy=BREAKINGTRADE",
        "symbol=TCS",
        "tracked_position=100 LONG",
        "sig_id=",
        "level=TP2",
        "kind=tp_hit",
        f"row={rid}",
        "attempts=1",
    ):
        assert field in line, field
    assert "close it by hand" in line


@pytest.mark.asyncio
@pytest.mark.usefixtures("instant_backoff")
async def test_a_fill_booked_in_the_ledger_before_the_raise_is_consumed_not_unconfirmed(
    env, real_exit
):
    real_exit.raises, real_exit.sweep_raises = 0, 1  # the exit is booked, then the sweep raises
    rid = _queue_exit("TP2", 100.0)
    await _passes(OutboxDrain(real_exit.handle))
    assert real_exit.send_calls == 1 and _exits_in_ledger() == 1
    assert _status(rid) == "consumed"


@pytest.mark.asyncio
@pytest.mark.usefixtures("instant_backoff")
async def test_a_partial_exit_that_raised_after_the_order_is_unconfirmed_and_sent_once(
    env, real_exit, logged
):
    real_exit.raises, real_exit.post_raises = 0, 1
    rid = _queue_exit("TP1", 50.0)
    await _passes(OutboxDrain(real_exit.handle))
    assert real_exit.send_calls == 1 and _status(rid) == "unconfirmed"
    assert logged.has("level=TP1", level="CRITICAL")


@pytest.mark.asyncio
@pytest.mark.usefixtures("instant_backoff")
async def test_an_unexpected_drain_error_after_the_dispatch_never_releases_an_exit(
    env, real_exit, monkeypatch, logged
):
    """The row write after the failure raises once: the exit must still not go back to pending."""
    real_exit.raises, real_exit.post_raises = 0, 1
    real_finish = ingest_outbox.finish
    boom = {"left": 1}

    def flaky(row_id, status, *a, **k):
        if status == "unconfirmed" and boom["left"]:
            boom["left"] -= 1
            raise sqlite3.OperationalError("disk I/O error")
        return real_finish(row_id, status, *a, **k)

    monkeypatch.setattr(ingest_outbox, "finish", flaky)
    rid = _queue_exit("TP2", 100.0)
    drain = OutboxDrain(real_exit.handle)
    await _passes(drain)
    assert real_exit.send_calls == 1 and _status(rid) == "unconfirmed"
    assert logged.has("EXIT UNCONFIRMED", level="CRITICAL")


@pytest.mark.asyncio
async def test_the_send_probe_belongs_to_its_own_dispatch_when_two_exits_run_together(
    env, monkeypatch
):
    """One exit fails before the order step and one after it, at the same time."""
    from signal_engine.engine import main

    sent = []

    async def fake_send(order):
        sent.append(order)
        return TradeResult(order_id="X", status=OrderStatus.SUCCESS, message="ok")

    monkeypatch.setattr(main, "send_order", fake_send)

    async def handle(text):
        await asyncio.sleep(0)
        if "INFY" in text:
            await main.send_order("INFY")
            await asyncio.sleep(0)
        raise RuntimeError("raised")

    early = _queue_exit("TP2", 100.0)
    late = _queue_exit("TP2", 100.0, symbol="INFY")
    drain = OutboxDrain(handle, exit_max_attempts=5)
    await drain.drain_once()
    assert sent == ["INFY"]
    assert _status(early) == "pending" and _status(late) == "unconfirmed"
    await _passes(drain, 3)
    assert sent == ["INFY"]


@pytest.mark.asyncio
async def test_a_caller_that_does_not_say_pre_send_is_treated_as_possibly_sent(env, logged):
    rid = _queue_exit("TP2", 100.0)
    assert ingest_outbox.claim(rid)
    drain = OutboxDrain(Recorder())
    row = {**_row(rid), "engine_attempts": 1}
    await drain._after_failure(row, True, datetime.now(UTC), RuntimeError("x"))
    assert _status(rid) == "unconfirmed" and logged.has("EXIT UNCONFIRMED", level="CRITICAL")


@pytest.mark.asyncio
@pytest.mark.usefixtures("instant_backoff")
async def test_an_exit_booked_by_the_capped_attempt_is_consumed_not_failed(env, real_exit, logged):
    """MAJOR: the last attempt sold and booked, then raised in the post-exit sweep."""
    real_exit.raises, real_exit.sweep_raises = 0, 1
    rid = _queue_exit("TP2", 100.0)
    drain = OutboxDrain(real_exit.handle, exit_max_attempts=1)
    await drain.drain_once()
    assert _sells(real_exit) == 1 and _exits_in_ledger() == 1
    assert _status(rid) == "consumed", _row(rid)["engine_note"]
    assert not logged.has("EXIT NOT DISPATCHED", level="CRITICAL")


@pytest.mark.asyncio
@pytest.mark.usefixtures("instant_backoff")
async def test_a_requeue_after_a_pre_send_failure_at_the_cap_follows_the_pre_send_rule(
    env, real_exit
):
    real_exit.raises = 99
    first = _queue_exit("TP2", 100.0)
    drain = OutboxDrain(real_exit.handle, exit_max_attempts=2)
    for _ in range(4):
        await drain.drain_once()
    assert _status(first) == "failed" and _sells(real_exit) == 0
    real_exit.raises = 0  # the order layer recovers; tp_watch queues the level again
    second = _queue_exit("TP2", 100.0)
    for _ in range(3):
        await drain.drain_once()
    assert _sells(real_exit) == 1 and _status(second) == "consumed"
    assert _row(second)["delivered"] == 1 and _exits_in_ledger() == 1
    assert "handed to the engine" in _row(second)["engine_note"]


def test_an_exit_failed_at_the_cap_leaves_no_duplicate_key_behind(env):
    from signal_engine.intake import validator

    validator._recent_signals.clear()
    rid = _queue_exit("TP2", 100.0)
    row = _row(rid)
    signal = parse(normalize(row["message"]))
    assert validator.validate(signal).status == ValidationStatus.VALID
    drain = OutboxDrain(Recorder(), exit_max_attempts=1)
    row["engine_attempts"] = 1
    asyncio.run(
        drain._after_failure(row, True, datetime.now(UTC), RuntimeError("x"), pre_send=True)
    )
    assert validator.validate(signal).status == ValidationStatus.VALID
    validator._recent_signals.clear()


# -- minor findings ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unadopted_tp_hit_with_an_unreadable_time_stamp_logs_critical(env, logged):
    _early_cutover()
    bad = _raw_row(BAD_STAMP, kind="tp_hit", message="BREAKINGTRADE EXIT\nSymbol: TCS")
    ingest_outbox.adopt_unowned(now=datetime.now(UTC))
    assert _status(bad) == "failed"
    assert logged.has("EXIT NOT DISPATCHED", level="CRITICAL")


@pytest.mark.asyncio
async def test_a_malformed_cutover_refuses_entries_once_and_still_lets_exits_go(env, logged):
    with sqlite3.connect(ingest_outbox.DB_PATH) as conn:
        conn.execute("UPDATE outbox_meta SET value = 'not a time' WHERE key = 'cutover_at'")
    entry_a = _queue_entry(age=1, symbol="INFY")
    entry_b = _queue_entry(age=1, symbol="WIPRO")
    exit_row = _queue_exit("TP2", 100.0)
    handle = Recorder()
    await OutboxDrain(handle).drain_once()
    assert _status(entry_a) == "failed" and _status(entry_b) == "failed"
    assert _status(exit_row) == "consumed" and len(handle.calls) == 1
    assert logged.count("cannot be read", level="CRITICAL") == 1


# ---------------------------------------------------------------------------------------------
# one unreadable row never stops the drain
# ---------------------------------------------------------------------------------------------

#: SQLite reads this as 2 March, Python refuses it: the row passes every SQL filter and then
#: origin_of() raises.
BAD_STAMP = "2026-02-30 10:00:00"


def _raw_row(created_at, *, status=None, kind="trade_signal", message=None, claimed=False):
    strategy = "BREAKINGTRADE"
    text = message or alerts.build_trade_signal_message(_plan(), strategy, "Runaway")
    with sqlite3.connect(ingest_outbox.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO outbox (created_at, kind, symbol, direction, scan, message, delivered, "
            "strategy, engine_status, engine_channel, engine_claimed_at, engine_attempts) "
            "VALUES (?, ?, 'TCS', 'up', 'Runaway', ?, 0, ?, ?, ?, ?, ?)",
            (
                created_at,
                kind,
                text,
                strategy,
                status,
                "intraday-breakingtrade-analyze" if status else None,
                created_at if claimed else None,
                1 if claimed else 0,
            ),
        )
    return _last_id()


def _early_cutover():
    with sqlite3.connect(ingest_outbox.DB_PATH) as conn:
        conn.execute(
            "UPDATE outbox_meta SET value = '2020-01-01 00:00:00' WHERE key = 'cutover_at'"
        )


@pytest.mark.asyncio
async def test_a_row_with_an_unreadable_time_stamp_does_not_stop_adoption(env, logged):
    _early_cutover()
    bad = _raw_row(BAD_STAMP)
    good = _old_poller_row("trade_signal", "BREAKINGTRADE", age=5)
    with sqlite3.connect(ingest_outbox.DB_PATH) as conn:
        conn.execute("UPDATE outbox SET engine_status = NULL WHERE rowid = ?", (bad,))
    counts = ingest_outbox.adopt_unowned(now=datetime.now(UTC))
    assert counts["failed"] == 1 and counts["adopted"] == 1
    assert _status(bad) == "failed" and _status(good) == "pending"
    assert logged.has(f"Outbox row {bad} has an unreadable created_at", level="ERROR")
    assert logged.has("symbol=TCS kind=trade_signal", level="ERROR")


@pytest.mark.asyncio
async def test_a_pending_row_with_an_unreadable_time_stamp_is_failed_and_the_rest_dispatched(
    env, logged
):
    bad = _raw_row(BAD_STAMP, status="pending")
    entry = _queue_entry(age=1, symbol="INFY")
    handle = Recorder()
    await OutboxDrain(handle).drain_once()
    assert _status(bad) == "failed" and _status(entry) == "consumed"
    assert len(handle.calls) == 1
    assert logged.has(f"Outbox row {bad} has an unreadable created_at", level="ERROR")
    # and it is not picked up again
    await OutboxDrain(handle).drain_once()
    assert len(handle.calls) == 1


@pytest.mark.asyncio
async def test_a_claimed_row_with_an_unreadable_time_stamp_does_not_block_recovery(env, logged):
    bad = _raw_row(BAD_STAMP, status="claimed", claimed=True)
    good = _queue_entry(age=5)
    _claim_and_die(good)
    counts = await OutboxDrain(Recorder()).recover()
    # Changed: the good claimed entry used to be released and consumed. It is now unconfirmed.
    assert counts["failed"] == 1 and counts["unconfirmed"] == 1
    assert _status(bad) == "failed" and _status(good) == "unconfirmed"
    assert logged.has(f"Outbox row {bad} has an unreadable created_at", level="ERROR")
    # start-up completes: run() gets past recovery instead of retrying it forever
    fresh = _queue_entry(symbol="INFY", age=5)
    task = asyncio.create_task(_fast(Recorder()).run())
    assert await _until(lambda: _status(fresh) == "consumed")
    await _stop(task)
    assert _status(good) == "unconfirmed"


# ---------------------------------------------------------------------------------------------
# the phase lookup never runs inside the SQLite write lock
# ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_adopting_an_old_poller_row_looks_up_the_phase_outside_the_write_lock(
    env, monkeypatch
):
    _old_poller_row(
        "trade_signal", "BREAKINGTRADE", age=500
    )  # settled first: an UPDATE already ran
    fresh = _old_poller_row("tp_hit", "BREAKINGTRADE", age=5)
    seen = []

    def lookup():
        try:
            with closing(sqlite3.connect(ingest_outbox.DB_PATH, timeout=0.05)) as probe:
                probe.execute(
                    "INSERT OR REPLACE INTO outbox_meta (key, value) VALUES ('probe', '1')"
                )
                probe.commit()
            seen.append("writable")
        except sqlite3.OperationalError:
            seen.append("locked")
        return "analyze"

    monkeypatch.setattr(alerts, "_current_phase", lookup)
    counts = ingest_outbox.adopt_unowned(now=datetime.now(UTC))
    assert seen and set(seen) == {"writable"}
    assert counts["adopted"] == 1 and _status(fresh) == "pending"
    assert _row(fresh)["engine_channel"] == "intraday-breakingtrade-analyze"


# ---------------------------------------------------------------------------------------------
# follow-ups: cancelled exit, unreadable ledger, cap message, the send_order wrapper
# ---------------------------------------------------------------------------------------------


class _Flight:
    """A handle_message stand-in for an exit that is in flight and can be held there."""

    def __init__(self, reach_send: bool):
        from signal_engine.engine import main

        self.reach_send = reach_send
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self.sends = 0
        self._main = main

    async def real_send(self, *args, **kwargs):
        self.sends += 1
        return None

    async def __call__(self, text):
        self.started.set()
        if self.reach_send:
            await self._main.send_order(object())
        await self.gate.wait()


async def _cancel_exit_in_flight(reach_send: bool):
    from signal_engine.engine import main

    rid = _queue_exit("TP2", 100.0)
    flight = _Flight(reach_send)
    with patch.object(main, "send_order", flight.real_send):
        assert ingest_outbox.claim(rid)
        row = ingest_outbox.fetch_claimed()[0]
        task = asyncio.create_task(OutboxDrain(flight)._process(row))
        await asyncio.wait_for(flight.started.wait(), 5)
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        flight.gate.set()
        await asyncio.sleep(0.05)
    return rid, flight


@pytest.mark.asyncio
async def test_a_drain_cancelled_after_the_order_step_ends_unconfirmed_at_once(env, logged):
    rid, flight = await _cancel_exit_in_flight(reach_send=True)
    assert flight.sends == 1
    assert _status(rid) == "unconfirmed"
    assert logged.has("EXIT UNCONFIRMED", level="CRITICAL")


@pytest.mark.asyncio
async def test_a_drain_cancelled_with_the_pipeline_still_running_ends_unconfirmed(env, logged):
    """The shielded pipeline may still reach the order step, so pre-send cannot be proven."""
    rid, flight = await _cancel_exit_in_flight(reach_send=False)
    assert _status(rid) == "unconfirmed"
    assert logged.has("EXIT UNCONFIRMED", level="CRITICAL")
    assert "outcome unknown" in _row(rid)["engine_note"]


@pytest.mark.asyncio
@pytest.mark.parametrize("full, expected", [(True, "pending"), (False, "unconfirmed")])
async def test_a_cancelled_exit_whose_pipeline_ended_before_any_order_is_released_by_rule(
    env, full, expected
):
    rid = _queue_exit("TP2", 100.0 if full else 50.0)
    assert ingest_outbox.claim(rid)
    row = ingest_outbox.fetch_claimed()[0]

    async def failed():
        raise RuntimeError("raised before the order step")

    task = asyncio.ensure_future(failed())
    await asyncio.sleep(0)
    assert task.done()
    task.exception()  # retrieved here so the loop does not warn
    drain = OutboxDrain(Recorder())
    await drain._settle_cancelled_exit(row, datetime.now(UTC), task, {"entered": False})
    assert _status(rid) == expected


@pytest.mark.asyncio
async def test_a_cancelled_entry_is_left_to_recovery(env):
    rid = _queue_entry()
    flight = _Flight(reach_send=False)
    assert ingest_outbox.claim(rid)
    row = ingest_outbox.fetch_claimed()[0]
    task = asyncio.create_task(OutboxDrain(flight)._process(row))
    await asyncio.wait_for(flight.started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    flight.gate.set()
    assert _status(rid) == "claimed"


@pytest.mark.asyncio
async def test_an_exit_with_an_unreadable_ledger_fails_closed_after_the_bound(
    env, monkeypatch, logged
):
    rid = _queue_exit("TP2", 100.0)
    _set(rid, engine_attempts=1)  # the next claim is attempt 2, so the ledger is read
    handle = Recorder()

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("ledger unreadable")

    monkeypatch.setattr(ingest_outbox, "_exit_written_since", broken)
    drain = OutboxDrain(handle, exit_max_attempts=3)
    await drain.drain_once()
    assert _status(rid) == "pending"
    await drain.drain_once()
    assert _status(rid) == "pending"
    await drain.drain_once()
    assert _status(rid) == "unconfirmed"
    assert handle.calls == []  # never sent
    assert logged.count("OUTBOX LEDGER UNREADABLE", level="CRITICAL") == 3
    assert logged.has("EXIT UNCONFIRMED", level="CRITICAL")


@pytest.mark.asyncio
async def test_an_entry_with_an_unreadable_ledger_ends_failed_after_the_bound(
    env, monkeypatch, logged
):
    rid = _queue_entry()
    handle = Recorder()

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("ledger unreadable")

    monkeypatch.setattr(db, "sig_id_exists", broken)
    drain = OutboxDrain(handle, exit_max_attempts=2)
    await drain.drain_once()
    assert _status(rid) == "pending"
    await drain.drain_once()
    assert _status(rid) == "failed"
    assert handle.calls == []
    assert logged.has("ENTRY NOT DISPATCHED", level="CRITICAL")


@pytest.mark.asyncio
async def test_a_ledger_that_recovers_resets_the_failure_count(env, monkeypatch):
    rid = _queue_exit("TP2", 100.0)
    _set(rid, engine_attempts=1)
    real = ingest_outbox._exit_written_since
    state = {"fail": True}

    def flaky(*args, **kwargs):
        if state["fail"]:
            raise sqlite3.OperationalError("ledger unreadable")
        return real(*args, **kwargs)

    monkeypatch.setattr(ingest_outbox, "_exit_written_since", flaky)
    drain = OutboxDrain(Recorder(), exit_max_attempts=3)
    await drain.drain_once()
    assert drain._ledger_failures == {rid: 1}
    state["fail"] = False
    await drain.drain_once()
    assert drain._ledger_failures == {}


@pytest.mark.asyncio
async def test_the_cap_message_says_the_stop_may_be_gone_and_the_position_unprotected(env, logged):
    rid = _queue_exit("TP2", 100.0)
    row = _row(rid)
    row["engine_attempts"] = 1
    assert ingest_outbox.claim(rid)
    drain = OutboxDrain(Recorder(), exit_max_attempts=1)
    await drain._after_failure(row, True, datetime.now(UTC), RuntimeError("x"), pre_send=True)
    line = next(m for m in logged.messages("CRITICAL") if "EXIT NOT DISPATCHED" in m)
    assert "No exit order was sent" in line
    assert "protective stop may already have been cancelled" in line
    assert "UNPROTECTED" in line and "Check the broker" in line


def test_the_unconfirmed_note_carries_the_tracked_position(env):
    rid = _queue_exit("TP2", 100.0)
    assert ingest_outbox.claim(rid)
    row = ingest_outbox.fetch_claimed()[0]
    asyncio.run(OutboxDrain(Recorder())._unconfirm(row, "test reason"))
    assert " | tracked_position=" in _row(rid)["engine_note"]


async def _echo(a, b=2, *, c=3):
    """doc"""
    return (a, b, c)


@pytest.mark.asyncio
async def test_the_wrapper_is_transparent_and_keeps_the_signature():
    import inspect

    async def boom(a):
        raise ValueError("same error")

    module = SimpleNamespace(send_order=_echo)
    ingest_outbox._wrap_send_order(module)
    wrapped = module.send_order
    assert wrapped is not _echo and wrapped._outbox_probe is True
    assert wrapped.__name__ == "_echo" and wrapped.__doc__ == "doc"
    assert inspect.signature(wrapped) == inspect.signature(_echo)
    assert await wrapped(1, c=9) == (1, 2, 9)  # no probe in scope: still works
    failing = SimpleNamespace(send_order=boom)
    ingest_outbox._wrap_send_order(failing)
    with pytest.raises(ValueError, match="same error"):
        await failing.send_order(1)


@pytest.mark.asyncio
async def test_the_wrapper_sets_the_probe_before_the_call_even_when_the_call_raises():
    async def boom():
        raise ValueError("late")

    module = SimpleNamespace(send_order=boom)
    ingest_outbox._wrap_send_order(module)
    probe = {"entered": False}
    token = ingest_outbox._SEND_PROBE.set(probe)
    try:
        with pytest.raises(ValueError):
            await module.send_order()
    finally:
        ingest_outbox._SEND_PROBE.reset(token)
    assert probe["entered"] is True


@pytest.mark.asyncio
async def test_a_send_through_executor_send_order_sets_the_probe_and_never_double_wraps(
    monkeypatch,
):
    from signal_engine.engine import executor, main

    calls = []

    async def real(order):
        calls.append(order)
        return "result"

    monkeypatch.setattr(executor, "send_order", real)
    monkeypatch.setattr(main, "send_order", real)
    ingest_outbox.install_send_probe()
    first = executor.send_order
    ingest_outbox.install_send_probe()
    ingest_outbox.install_send_probe()
    assert executor.send_order is first and main.send_order is not real
    assert first.__wrapped__ is real  # one layer only
    probe = {"entered": False}
    token = ingest_outbox._SEND_PROBE.set(probe)
    try:
        assert await executor.send_order("order") == "result"
    finally:
        ingest_outbox._SEND_PROBE.reset(token)
    assert probe["entered"] is True and calls == ["order"]


def test_the_autouse_fixture_unwraps_back_to_the_real_function():
    async def real(order):
        return order

    module = SimpleNamespace(send_order=real)
    ingest_outbox._wrap_send_order(module)
    assert _unwrap(module.send_order) is real


# ---------------------------------------------------------------------------------------------
# entry retry integrity (fail closed), run through the REAL main.handle_message,
# dispatch_signal and validator. Only the broker and order layer is patched.
# ---------------------------------------------------------------------------------------------


@pytest.fixture
def real_entry(env):
    from signal_engine.engine import main
    from signal_engine.intake import validator

    validator._recent_signals.clear()
    ok = TradeResult(order_id="BUY001", status=OrderStatus.SUCCESS, message="ok")
    sl_r = TradeResult(order_id="SL001", status=OrderStatus.SUCCESS, message="ok")
    tp_r = TradeResult(order_id="TP001", status=OrderStatus.SUCCESS, message="ok")
    # build_raises: build_order calls that raise BEFORE the send. send_raises: send calls that
    # raise. save_raises: ledger writes that raise AFTER the broker accepted the order.
    # fill_raises: the fill lookup after the ledger row raises.
    state = SimpleNamespace(
        builds=0, build_raises=0, orders=[], send_raises=0, save_raises=0, fill_raises=0
    )

    def build_order(*args, **kwargs):
        state.builds += 1
        if state.builds <= state.build_raises:
            raise RuntimeError("order layer unavailable")
        return MagicMock()

    async def send(*args, **kwargs):
        if state.send_raises > 0:
            state.send_raises -= 1
            raise RuntimeError("order function raised")
        state.orders.append(args)
        return ok

    def save(signal, order, result):
        if state.save_raises > 0:
            state.save_raises -= 1
            raise RuntimeError("ledger write failed after the order")
        if not db.sig_id_exists(signal.sig_id):
            db.save_declined(signal, stage="test", reason="stands for the booked entry row")
        return 1

    async def fill(*args, **kwargs):
        if state.fill_raises > 0:
            state.fill_raises -= 1
            raise RuntimeError("order book unavailable after the order")
        return None

    with (
        patch("signal_engine.engine.main.risk_engine") as risk,
        patch("signal_engine.engine.main.fetch_available_capital", new_callable=AsyncMock) as cap,
        patch("signal_engine.engine.main.fetch_funds_available", new_callable=AsyncMock) as funds,
        patch("signal_engine.engine.main.adjust_qty_for_margin", new_callable=AsyncMock) as margin,
        patch("signal_engine.engine.main.build_order", side_effect=build_order),
        patch("signal_engine.engine.main.send_order", side_effect=send),
        patch(
            "signal_engine.engine.main.send_bracket_legs",
            new_callable=AsyncMock,
            return_value=(sl_r, tp_r),
        ),
        patch("signal_engine.engine.main.fetch_order_fill_price", side_effect=fill),
        patch("signal_engine.engine.main.save", side_effect=save),
        patch("signal_engine.engine.main.tracker", new_callable=tracker_mock),
    ):
        cap.return_value, funds.return_value, margin.return_value = 200_000.0, 1_000_000.0, 50
        risk.check_exposure.return_value = True
        risk.max_open_positions = 3
        risk.effective_max_open_positions_for.return_value = 3
        risk.get_sizing_capital.return_value = 200_000.0
        risk.calculate_quantity.return_value = 50
        state.handle = main.handle_message
        yield state
    validator._recent_signals.clear()


def _entry_ledger_rows() -> int:
    return db._get_connection().execute("SELECT COUNT(*) FROM trades").fetchone()[0]


@pytest.mark.asyncio
async def test_an_entry_whose_send_raised_is_sent_once_and_ends_unconfirmed(
    env, real_entry, logged
):
    rid = _queue_entry(age=3)
    real_entry.send_raises = 1
    drain = OutboxDrain(real_entry.handle)
    for _ in range(4):
        await drain.drain_once()
    assert real_entry.orders == []  # the one send attempt raised; none was repeated
    assert _status(rid) == "unconfirmed" and _row(rid)["engine_attempts"] == 1
    sig = _row(rid)["engine_sig_id"]
    assert logged.has("ENTRY UNCONFIRMED", level="CRITICAL")
    line = next(m for m in logged.messages("CRITICAL") if "ENTRY UNCONFIRMED" in m)
    for part in (
        "strategy=BREAKINGTRADE",
        "symbol=TCS",
        "side=BUY",
        f"row={rid}",
        f"sig_id={sig}",
        "kind=trade_signal",
        "attempts=1",
        "claimed=",
        "raised at or after the order step",
        "Check the broker position for this strategy and symbol",
    ):
        assert part in line, part
    # a second engine run does not pick it up either
    await OutboxDrain(real_entry.handle).recover()
    await OutboxDrain(real_entry.handle).drain_once()
    assert _status(rid) == "unconfirmed" and real_entry.orders == []


@pytest.mark.asyncio
async def test_an_accepted_order_then_a_ledger_failure_is_one_buy_and_unconfirmed(
    env, real_entry, logged
):
    rid = _queue_entry(age=3)
    real_entry.save_raises = 1
    drain = OutboxDrain(real_entry.handle)
    for _ in range(4):
        await drain.drain_once()
    assert len(real_entry.orders) == 1  # one BUY in total, never a second
    assert _status(rid) == "unconfirmed" and _entry_ledger_rows() == 0
    assert logged.has("ENTRY UNCONFIRMED", level="CRITICAL")


@pytest.mark.asyncio
async def test_a_raise_after_the_entry_is_in_the_ledger_is_consumed_with_one_buy(env, real_entry):
    rid = _queue_entry(age=3)
    real_entry.fill_raises = 5
    drain = OutboxDrain(real_entry.handle)
    for _ in range(3):
        await drain.drain_once()
    assert len(real_entry.orders) == 1
    assert _status(rid) == "consumed" and _entry_ledger_rows() == 1


@pytest.mark.asyncio
async def test_a_fresh_entry_that_failed_before_the_send_is_retried_and_sent_once(env, real_entry):
    rid = _queue_entry(age=3)
    real_entry.build_raises = 1
    drain = OutboxDrain(real_entry.handle)
    await drain.drain_once()
    assert real_entry.orders == [] and _status(rid) == "pending"
    for _ in range(3):
        await drain.drain_once()
    assert len(real_entry.orders) == 1  # exactly one BUY
    assert _status(rid) == "consumed" and _row(rid)["engine_attempts"] == 2


@pytest.mark.asyncio
async def test_a_stale_entry_that_failed_before_the_send_is_expired_not_retried(env, real_entry):
    rid = _queue_entry(age=LIMIT + 5)
    real_entry.build_raises = 5
    drain = OutboxDrain(real_entry.handle)
    for _ in range(3):
        await drain.drain_once()
    assert real_entry.orders == [] and _status(rid) == "expired"


@pytest.mark.asyncio
async def test_a_drain_error_after_the_entry_reached_the_send_is_unconfirmed(
    env, real_entry, monkeypatch, logged
):
    rid = _queue_entry(age=3)
    drain = OutboxDrain(real_entry.handle)
    real_finish = ingest_outbox.finish
    calls = []

    def finish(row_id, status, *args, **kwargs):
        calls.append(status)
        if status == ingest_outbox.CONSUMED and len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real_finish(row_id, status, *args, **kwargs)

    monkeypatch.setattr(ingest_outbox, "finish", finish)
    await drain.drain_once()
    await drain.drain_once()
    assert len(real_entry.orders) == 1
    assert _status(rid) == "unconfirmed" and logged.has("ENTRY UNCONFIRMED", level="CRITICAL")


@pytest.mark.asyncio
async def test_recover_does_not_release_a_claimed_entry_and_logs_every_field(env, logged):
    rid = _queue_entry(age=5)
    _claim_and_die(rid)
    handle = Recorder()
    counts = await OutboxDrain(handle).recover()
    assert counts["unconfirmed"] == 1 and counts["pending"] == 0
    assert _status(rid) == "unconfirmed" and handle.calls == []
    line = next(m for m in logged.messages("CRITICAL") if "ENTRY UNCONFIRMED" in m)
    sig = _row(rid)["engine_sig_id"]
    for part in (
        "strategy=BREAKINGTRADE",
        "symbol=TCS",
        "side=BUY",
        f"row={rid}",
        f"sig_id={sig}",
        "kind=trade_signal",
        "attempts=1",
        "claimed=",
        "restart recovery",
        "Check the broker position for this strategy and symbol",
    ):
        assert part in line, part
    assert logged.has("ENTRY UNCONFIRMED", level="CRITICAL")


@pytest.mark.asyncio
async def test_recover_consumes_a_claimed_entry_found_in_the_ledger_and_leaves_pending_alone(env):
    claimed = _queue_entry(age=5)
    _claim_and_die(claimed)
    signal = parse(
        normalize(_row(claimed)["message"] + f"\nSigID: {_row(claimed)['engine_sig_id']}")
    )
    db.save_declined(signal, stage="test", reason="booked")
    waiting = _queue_entry(symbol="INFY", age=5)
    handle = Recorder()
    drain = OutboxDrain(handle)
    counts = await drain.recover()
    assert counts["consumed"] == 1 and _status(claimed) == "consumed"
    assert _status(waiting) == "pending"
    await drain.drain_once()
    assert len(handle.calls) == 1 and _status(waiting) == "consumed"


@pytest.mark.asyncio
async def test_two_drains_and_a_recover_never_send_one_entry_twice(env, real_entry, monkeypatch):
    rid = _queue_entry(age=3)
    real_entry.send_raises = 1
    monkeypatch.setattr(ingest_outbox, "owner_alive", lambda owner: True)
    a, b, c = (OutboxDrain(real_entry.handle) for _ in range(3))
    await asyncio.gather(a.drain_once(), b.drain_once(), c.recover(), c.drain_once())
    await asyncio.gather(a.drain_once(), b.drain_once(), c.recover())
    assert len(real_entry.orders) == 0 and real_entry.send_raises == 0  # one attempt in total
    assert _status(rid) == "unconfirmed"
    # the same race with a send that succeeds: one BUY
    real_entry.send_raises = 0
    rid2 = _queue_entry(symbol="INFY", age=3)
    await asyncio.gather(a.drain_once(), b.drain_once(), c.recover(), c.drain_once())
    assert len(real_entry.orders) == 1 and _status(rid2) == "consumed"


# ---------------------------------------------------------------------------------------------
# follow-up: a _process error is logged; a missing signal table is waited for, never created
# ---------------------------------------------------------------------------------------------


def _capture_log():
    from loguru import logger as sink_logger

    records = []
    handler = sink_logger.add(lambda m: records.append(m.record), level="DEBUG")
    return records, lambda: sink_logger.remove(handler)


@pytest.mark.asyncio
async def test_an_error_raised_by_process_itself_is_logged_and_the_other_rows_still_run(
    env, monkeypatch
):
    exit_id = _queue_exit()
    entry_id = _queue_entry(symbol="INFY")
    other_id = _queue_entry(symbol="SBIN")
    drain = OutboxDrain(Recorder())
    real = drain._process
    seen = []

    async def flaky(row):
        if row["id"] in (exit_id, entry_id):
            raise ValueError("boom " + str(row["id"]))
        seen.append(row["id"])
        await real(row)

    monkeypatch.setattr(drain, "_process", flaky)
    records, stop = _capture_log()
    try:
        assert await drain.drain_once() == 3
    finally:
        stop()
    assert seen == [other_id]
    by_level = {}
    for r in records:
        if "stopped with an unexpected error" in r["message"]:
            by_level[r["level"].name] = r["message"]
    assert f"row {exit_id}" in by_level["CRITICAL"] and "BREAKINGTRADE" in by_level["CRITICAL"]
    assert "TCS" in by_level["CRITICAL"] and "tp_hit" in by_level["CRITICAL"]
    assert f"row {entry_id}" in by_level["ERROR"] and "INFY" in by_level["ERROR"]
    assert "trade_signal" in by_level["ERROR"]
    # row states are untouched by the logging
    assert _status(exit_id) == "claimed" and _status(entry_id) == "claimed"


@pytest.mark.asyncio
async def test_a_missing_database_file_is_waited_for_and_never_created(tmp_path, monkeypatch):
    path = str(tmp_path / "later.db")
    monkeypatch.setattr(ingest_outbox, "DB_PATH", path)
    monkeypatch.setattr(store, "_DB_PATH", path)
    drain = OutboxDrain(Recorder(), poll_seconds=0.001, missing_table_seconds=0.01)
    records, stop = _capture_log()
    task = asyncio.create_task(drain._start_up())
    try:
        await asyncio.sleep(0.15)
        assert not task.done()
        assert not Path(path).exists()
        warned = [r for r in records if r["message"].startswith("The BreakingTrade database has")]
        assert len(warned) == 1 and warned[0]["level"].name == "WARNING"
        assert not [r for r in records if r["level"].name in ("ERROR", "CRITICAL")]
        with alerts._connect():  # the poller creates the schema
            pass
        await asyncio.wait_for(task, timeout=5)
    finally:
        stop()
        task.cancel()
    assert drain._prepared and drain._recovered
    assert await drain.drain_once() == 0


@pytest.mark.asyncio
async def test_a_file_without_an_alerts_table_is_left_alone_until_the_table_appears(
    tmp_path, monkeypatch
):
    path = str(tmp_path / "empty.db")
    sqlite3.connect(path).close()
    monkeypatch.setattr(ingest_outbox, "DB_PATH", path)
    monkeypatch.setattr(store, "_DB_PATH", path)
    before = Path(path).read_bytes()
    drain = OutboxDrain(Recorder(), poll_seconds=0.001, missing_table_seconds=0.01)
    records, stop = _capture_log()
    task = asyncio.create_task(drain._start_up())
    try:
        await asyncio.sleep(0.1)
        assert not task.done() and Path(path).read_bytes() == before
        assert not [r for r in records if r["level"].name in ("ERROR", "CRITICAL")]
        with alerts._connect():
            pass
        await asyncio.wait_for(task, timeout=5)
    finally:
        stop()
        task.cancel()
    assert drain._prepared


@pytest.mark.asyncio
async def test_a_file_that_is_not_a_database_still_logs_critical_and_does_not_just_wait(
    tmp_path, monkeypatch
):
    path = str(tmp_path / "garbage.db")
    Path(path).write_bytes(b"this is not an sqlite database " * 20)
    monkeypatch.setattr(ingest_outbox, "DB_PATH", path)
    monkeypatch.setattr(store, "_DB_PATH", path)
    drain = OutboxDrain(Recorder(), poll_seconds=0.001, missing_table_seconds=0.01)
    records, stop = _capture_log()
    task = asyncio.create_task(drain._start_up())
    try:
        await asyncio.sleep(0.3)
        assert not task.done()
        levels = [r["level"].name for r in records]
        assert "CRITICAL" in levels
        assert not [r for r in records if r["message"].startswith("The BreakingTrade database has")]
    finally:
        stop()
        task.cancel()
    assert not drain._prepared


def test_resolve_on_a_missing_path_creates_no_file_and_returns_false(tmp_path):
    path = tmp_path / "nowhere.db"
    assert ingest_outbox.resolve_unconfirmed(1, "checked", path=str(path)) is False
    assert not path.exists()
