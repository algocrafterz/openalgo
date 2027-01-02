"""Operator Telegram alert for an unresolved entry hold (owner decision 2027-01-02).

The one outgoing notification the engine makes. Pinned here: it rides the existing hold
escalation cadence, picks the analyze or live channel from the engine's mode, is switched off
by config, and can never affect reconcile, order handling or hold state or leak the token.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from signal_engine.analysis.breakingtrade import alerts
from signal_engine.common.timeutils import IST
from signal_engine.engine import hold_telegram, main, mode_guard, order_reconcile, orphan_watch
from signal_engine.tests.engine.test_orphan_watch import _cfg, swept_hold  # noqa: F401

TOKEN = "123456:SECRET-TOKEN-VALUE"
NOW = datetime(2026, 12, 30, 10, 30, 0, tzinfo=IST)
ANALYZE_KEY, LIVE_KEY = "SIGNAL_ENGINE_ANALYZE_CHAT_ID", "SIGNAL_ENGINE_LIVE_CHAT_ID"


def _hold(evidence="complete=['2612300001']"):
    return SimpleNamespace(
        strategy="BREAKINGTRADE-TAIL", symbol="ATHERENERG", action="BUY", quantity=100,
        exchange="NSE", row_id=7, since=NOW - timedelta(minutes=1), state="UNRESOLVED",
        evidence=evidence,
    )


@pytest.fixture
def wired(monkeypatch):
    """Real module, fake sender, inline 'thread', in-memory config and env."""
    sent = []
    state = SimpleNamespace(
        sent=sent, cfg={"enabled": True, "analyze_chat_id_key": ANALYZE_KEY,
                        "live_chat_id_key": LIVE_KEY, "timeout_seconds": 5},
        env={"BREAKINGTRADE_BOT_TOKEN": TOKEN, ANALYZE_KEY: "-111", LIVE_KEY: "-222"},
        result="ok",
    )

    def fake_send(text, chat_id, timeout=5.0):
        sent.append((text, chat_id, timeout))
        if isinstance(state.result, Exception):
            raise state.result
        return state.result

    monkeypatch.setattr(hold_telegram, "_send_fn", fake_send)
    monkeypatch.setattr(hold_telegram, "_spawn", lambda fn: fn())
    monkeypatch.setattr(hold_telegram, "_read_section", lambda: state.cfg)
    monkeypatch.setattr(hold_telegram, "_read_env", lambda: state.env)
    monkeypatch.setattr(hold_telegram, "_phase", lambda: state.__dict__.get("phase", "analyze"))
    hold_telegram.reset()
    yield state
    hold_telegram.reset()


def test_sends_plain_ascii_text_with_every_required_fact(wired):
    hold_telegram.notify(_hold(), "ENTRY HOLD ESCALATION: x NO STOP EXISTS")
    ((text, chat, timeout),) = wired.sent
    assert chat == "-111" and timeout == 5
    text.encode("ascii")
    assert "NO STOP EXISTS" in text and "2612300001" in text
    full = hold_telegram.build_text(_hold(), orphan_watch.hold_message(_hold(), NOW, "COMPLETE"))
    for needle in ("ATHERENERG", "BREAKINGTRADE-TAIL", "BUY 100", "--resolve-entry 7",
                   "NO STOP EXISTS", "2612300001"):
        assert needle in full
    assert TOKEN not in full


def test_sandbox_uses_analyze_keys_and_live_uses_live_keys(wired):
    wired.phase = "analyze"
    hold_telegram.notify(_hold(), "m")
    wired.phase = "live"
    hold_telegram.notify(_hold(), "m")
    assert [c for _t, c, _o in wired.sent] == ["-111", "-222"]
    assert wired.sent[0][0].startswith("[PAPER] ") and wired.sent[1][0].startswith("[LIVE] ")


def test_missing_live_keys_sends_nothing_and_warns_once(wired, logged):
    wired.phase = "live"
    del wired.env[LIVE_KEY]
    for _ in range(3):
        hold_telegram.notify(_hold(), "m")
    assert wired.sent == []
    assert logged.count(LIVE_KEY) == 1
    assert logged.count("hold Telegram alert", "WARNING") == 1
    assert "-222" not in logged.text() and TOKEN not in logged.text()


def test_missing_token_sends_nothing_and_warns_once(wired, logged):
    del wired.env["BREAKINGTRADE_BOT_TOKEN"]
    hold_telegram.notify(_hold(), "m")
    hold_telegram.notify(_hold(), "m")
    assert wired.sent == [] and logged.count("BREAKINGTRADE_BOT_TOKEN") == 1


@pytest.mark.parametrize("cfg", [{"enabled": False}, {}, None])
def test_disabled_or_absent_section_sends_nothing(wired, cfg):
    wired.cfg = cfg
    hold_telegram.notify(_hold(), "m")
    assert wired.sent == []


def test_sender_exception_never_escapes_and_leaks_nothing(wired, logged):
    wired.result = RuntimeError(f"https://api.x/bot{TOKEN}/y refused")
    hold_telegram.notify(_hold(), "m")  # must not raise
    assert TOKEN not in logged.text("DEBUG") and "/bot" not in logged.text("DEBUG")
    assert logged.has("RuntimeError")


def test_failure_result_is_logged_without_url_or_token(wired, logged):
    wired.result = "http 400"
    hold_telegram.notify(_hold(), "m")
    assert logged.has("http 400") and TOKEN not in logged.text("DEBUG")


def test_a_hung_sender_does_not_block_the_caller(monkeypatch, wired):
    release = threading.Event()
    monkeypatch.setattr(hold_telegram, "_send_fn", lambda t, c, timeout=5.0: release.wait(10))
    monkeypatch.setattr(hold_telegram, "_spawn", hold_telegram._spawn_thread)
    start = time.monotonic()
    hold_telegram.notify(_hold(), "m")
    assert time.monotonic() - start < 1.0
    release.set()


def test_real_sender_scrubs_token_from_failures(monkeypatch):
    monkeypatch.setattr(alerts, "_env", lambda: {"BREAKINGTRADE_BOT_TOKEN": TOKEN})

    def boom(url, **kw):
        raise ConnectionError(f"failed for {url}")

    monkeypatch.setattr(alerts.httpx, "post", boom)
    out = alerts.send_operator("x", "-1")
    assert out == "ConnectionError" and TOKEN not in out
    monkeypatch.setattr(alerts.httpx, "post", lambda url, **kw: SimpleNamespace(status_code=400))
    assert alerts.send_operator("x", "-1") == "http 400"
    monkeypatch.setattr(alerts.httpx, "post", lambda url, **kw: SimpleNamespace(status_code=200))
    assert alerts.send_operator("x", "-1") == "ok"
    monkeypatch.setattr(alerts, "_env", lambda: {})
    assert alerts.send_operator("x", "-1") == "no token"


def test_phase_reads_the_engines_last_known_mode(monkeypatch):
    mode_guard.reset()
    assert hold_telegram._phase_from_guard() == "analyze"
    mode_guard.prime("live")
    assert hold_telegram._phase_from_guard() == "live"
    mode_guard.reset()


# --- through the real escalation call site ------------------------------------------------------


def test_sweep_sends_on_open_and_repeat_cadence_only(swept_hold, wired):  # noqa: F811
    cfg = _cfg(hold_escalation_age_minutes=0.0, hold_re_alert_seconds=600.0)
    with patch.object(main.orphan_config, "get", return_value=cfg):
        now = datetime.now(IST)
        main._escalate_entry_hold(swept_hold, now)
        main._escalate_entry_hold(swept_hold, now + timedelta(seconds=300))
        assert len(wired.sent) == 1
        main._escalate_entry_hold(swept_hold, now + timedelta(seconds=601))
        assert len(wired.sent) == 2
    assert order_reconcile.get_uncertain(swept_hold.strategy, swept_hold.symbol) is swept_hold


def test_failing_sender_does_not_change_hold_state(swept_hold, wired):  # noqa: F811
    wired.result = RuntimeError("boom")
    before = (swept_hold.state, swept_hold.evidence)
    cfg = _cfg(hold_escalation_age_minutes=0.0)
    with patch.object(main.orphan_config, "get", return_value=cfg):
        main._escalate_entry_hold(swept_hold, datetime.now(IST))
    assert (swept_hold.state, swept_hold.evidence) == before
    assert order_reconcile.get_uncertain(swept_hold.strategy, swept_hold.symbol) is swept_hold


def test_notifier_failure_is_swallowed_by_the_escalation(swept_hold, monkeypatch):
    monkeypatch.setattr(hold_telegram, "notify", lambda *a, **k: (_ for _ in ()).throw(ValueError("x")))
    cfg = _cfg(hold_escalation_age_minutes=0.0)
    with patch.object(main.orphan_config, "get", return_value=cfg):
        main._escalate_entry_hold(swept_hold, datetime.now(IST))  # must not raise


def test_late_adoption_stays_disabled():
    assert order_reconcile.LATE_ADOPTION_ENABLED is False
