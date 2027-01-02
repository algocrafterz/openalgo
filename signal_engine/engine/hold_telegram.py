"""Operator Telegram alert for an unresolved entry hold. Notification only.

Owner decision 2027-01-02: the single exception to the 2026-11-24 rule that the engine sends no
outgoing Telegram. main._escalate_entry_hold calls notify() when orphan_watch.hold_escalation
returns text, so the cadence is that of the escalation (at once on a definite fill or at
hold_escalation_age_minutes, then every hold_re_alert_seconds, none once the hold is resolved).

notify() never raises, never blocks (the send runs on a daemon thread with a short timeout) and
touches no order, reconcile or hold state. Paper mode posts to the signal-engine-analyze channel,
live mode to signal-engine-live. The bot token is BREAKINGTRADE_BOT_TOKEN; the two chat ids are
.env keys named in config.yaml `hold_telegram`. Missing keys: no send, one warning per key.
Failures log the result class or HTTP status only, never a URL (the token sits in it).
"""

from __future__ import annotations

import threading

from loguru import logger

from signal_engine.common import config as _config
from signal_engine.engine import mode_guard

SECTION = "hold_telegram"
_PHASE_TAG = {"analyze": "[PAPER] ", "live": "[LIVE] "}
_KEY_FOR_PHASE = {"analyze": "analyze_chat_id_key", "live": "live_chat_id_key"}
_TOKEN_KEY = "BREAKINGTRADE_BOT_TOKEN"
_warned: set = set()


def reset() -> None:
    _warned.clear()


def _read_section() -> dict | None:
    section = _config._load_yaml().get(SECTION)
    return section if isinstance(section, dict) else None


def _read_env() -> dict:
    import os

    from signal_engine.analysis.breakingtrade import alerts

    env = dict(alerts._env())
    for key in (_TOKEN_KEY, *(env_key for env_key in os.environ if env_key.startswith("SIGNAL_ENGINE_"))):
        if not env.get(key) and os.environ.get(key):
            env[key] = os.environ[key]
    return env


def _phase_from_guard() -> str:
    """The engine's last known mode (no network call); analyze until one is known."""
    return "live" if mode_guard._cache.get("phase") == "live" else "analyze"


_phase = _phase_from_guard


def _send_default(text: str, chat_id: str, timeout: float = 5.0) -> str:
    from signal_engine.analysis.breakingtrade import alerts

    return alerts.send_operator(text, chat_id, timeout)


_send_fn = _send_default


def _spawn_thread(fn) -> None:
    threading.Thread(target=fn, name="hold-telegram", daemon=True).start()


_spawn = _spawn_thread


def _warn_once(key: str, message: str) -> None:
    if key not in _warned:
        _warned.add(key)
        logger.warning(message)


def build_text(hold, message: str) -> str:
    """The alert: the escalation text plus the order-book evidence (carries the order ids)."""
    evidence = str(getattr(hold, "evidence", "") or "")
    text = message if not evidence else f"{message} Order evidence: {evidence}"
    return text.encode("ascii", "replace").decode("ascii")


def notify(hold, message: str) -> None:
    """Send the hold alert to the channel for the current mode. Never raises, never blocks."""
    try:
        section = _read_section()
        if not section or section.get("enabled") is not True:
            return
        phase = _phase()
        env = _read_env()
        name_key = section.get(_KEY_FOR_PHASE[phase])
        chat_id = str(env.get(name_key) or "").strip() if name_key else ""
        if not env.get(_TOKEN_KEY):
            _warn_once(_TOKEN_KEY, f"hold Telegram alert disabled: {_TOKEN_KEY} is not set")
            return
        if not chat_id:
            _warn_once(
                f"chat:{phase}",
                f"hold Telegram alert disabled for {phase} mode: .env key {name_key} is not set",
            )
            return
        text = _PHASE_TAG[phase] + build_text(hold, message)
        timeout = float(section.get("timeout_seconds") or 5)
        symbol, strategy = hold.symbol, hold.strategy

        def deliver() -> None:
            try:
                result = _send_fn(text, chat_id, timeout)
            except Exception as exc:  # noqa: BLE001 - the message may carry the URL: class only
                result = type(exc).__name__
            if result == "ok":
                logger.info(f"Hold Telegram alert sent for {symbol} [{strategy}] ({phase})")
            else:
                logger.warning(
                    f"Hold Telegram alert NOT delivered for {symbol} [{strategy}]: {result}"
                )

        _spawn(deliver)
    except Exception as exc:  # noqa: BLE001 - an alert must never break the sweep
        logger.warning(f"Hold Telegram alert skipped: {type(exc).__name__}")
