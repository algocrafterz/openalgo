"""Every live decline of a BREAKINGTRADE-RI signal leaves a DECLINED row with stage and reason.

The Not Traded page (/logs/not-traded) lists trades.db DECLINED rows. A refusal that writes no
row is invisible there. BREAKINGTRADE and BREAKINGTRADE-RI alerts carry a "[LIVE] "/"[PAPER] "
phase tag (analysis/breakingtrade/alerts.py), and the listener's refusal recorder used to call
parse() on the raw text, which returns None for a tagged message: a phase-mismatch or stale
refusal of an RI signal was logged and then recorded nowhere.

Every test here writes to the per-test trades.db that conftest redirects; never the real file.
"""

import sqlite3
from unittest.mock import AsyncMock, patch

import pytest

from signal_engine.engine import db as engine_db
from signal_engine.engine import mode_guard
from signal_engine.intake.listener import _make_handler, _record_phase_decline
from signal_engine.engine.main import _handle_entry
from signal_engine.tests.engine.test_main_characterization import _entry_signal, harness

RI_LIVE_ALERT = (
    "[LIVE] BREAKINGTRADE-RI LONG\n"
    "Symbol: BANKBARODA\n"
    "Entry: 297.1\n"
    "SL: 289.36\n"
    "TP: 300.15\n"
    "Time: 12:05\n"
    "SigID: BTO-TEST-0001"
)


def _rows():
    conn = sqlite3.connect(engine_db._DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM trades ORDER BY id")]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _live_mode(monkeypatch):
    mode_guard.reset()
    monkeypatch.setattr(engine_db, "_TRADE_MODE", "live")
    yield
    mode_guard.reset()


class _Msg:
    def __init__(self, text):
        self.text = text


class _Event:
    def __init__(self, chat_id, text):
        self.chat_id = chat_id
        self.message = _Msg(text)


def test_a_phase_tagged_ri_alert_is_recorded():
    _record_phase_decline(RI_LIVE_ALERT, "intraday-breakingtrade-ri-live", "stale by 400s (limit 300s)")
    rows = _rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["strategy"] == "BREAKINGTRADE-RI"
    assert row["symbol"] == "BANKBARODA"
    assert row["status"] == "DECLINED"
    assert row["trade_mode"] == "live"
    assert row["sig_id"] == "BTO-TEST-0001"
    assert row["message"] == "[channel_phase] [intraday-breakingtrade-ri-live] stale by 400s (limit 300s)"


def test_a_tagged_exit_alert_is_still_not_recorded_as_a_decline():
    """Only entries are not-traded signals; the recorder's LONG/SHORT rule is unchanged."""
    _record_phase_decline(
        "[LIVE] BREAKINGTRADE-RI TP1 HIT | BANKBARODA\nExit: 300.15", "x-live", "stale"
    )
    assert _rows() == []


@pytest.mark.asyncio
async def test_a_live_ri_channel_refused_by_the_phase_gate_is_recorded():
    on_message = AsyncMock()
    handler = _make_handler(on_message, {-1: "intraday-breakingtrade-ri-live"})
    mode_guard.prime("analyze")
    with patch("signal_engine.intake.listener._is_stale", return_value=None):
        await handler(_Event(-1, RI_LIVE_ALERT))
    on_message.assert_not_awaited()  # still refused: the decision is unchanged
    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["strategy"] == "BREAKINGTRADE-RI"
    assert rows[0]["message"].startswith("[channel_phase] [intraday-breakingtrade-ri-live] channel is a LIVE")


@pytest.mark.asyncio
async def test_a_stale_live_ri_entry_is_recorded_and_not_dispatched():
    on_message = AsyncMock()
    handler = _make_handler(on_message, {-1: "intraday-breakingtrade-ri-live"})
    mode_guard.prime("live")
    with patch("signal_engine.intake.listener._is_stale", return_value=400.0):
        await handler(_Event(-1, RI_LIVE_ALERT))
    on_message.assert_not_awaited()
    rows = _rows()
    assert len(rows) == 1 and rows[0]["message"].startswith("[channel_phase] [intraday-breakingtrade-ri-live] stale by 400s")


@pytest.mark.asyncio
async def test_a_live_price_band_decline_in_main_is_recorded_with_stage_and_reason():
    """main._handle_entry in live mode: sizing returns 0 (entry below the RI minimum price)."""
    h = harness()
    h.risk.calculate_quantity.return_value = 0
    h.risk.zero_quantity_reason.return_value = "entry 120.00 is below the strategy's minimum price 150"
    with h.stack:
        await _handle_entry(_entry_signal(strategy="BREAKINGTRADE-RI", symbol="IDEA", entry=120.0, sl=118.0, tp=124.0))
    h.send_order.assert_not_awaited()
    rows = _rows()
    assert len(rows) == 1
    row = rows[0]
    assert (row["strategy"], row["status"], row["trade_mode"]) == ("BREAKINGTRADE-RI", "DECLINED", "live")
    assert row["message"].startswith("[sizing] Sizing returned 0 for IDEA: entry 120.00 is below")
